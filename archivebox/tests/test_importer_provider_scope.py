"""Keep optional browser-provider credentials scoped during a package upgrade."""

import pytest


@pytest.mark.django_db
def test_importer_provider_keys_follow_installed_capture_schema(admin_user):
    from archivebox.importers.models import ImporterSource
    from archivebox.importers.service import _importer_env
    from archivebox.machine.models import Machine
    from archivebox.personas.models import Persona
    from archivebox.plugins.discovery import discover_plugin_configs, get_plugin_catalog

    machine = Machine.current()
    machine.config = {
        "ANTHROPIC_API_KEY": "synthetic-machine-anthropic",
        "EXA_SEARCH_API_KEY": "synthetic-machine-exa",
    }
    machine.save(update_fields=["config"])
    persona = Persona.objects.create(
        name="Synthetic provider scope",
        created_by=admin_user,
        config={"OPENAI_API_KEY": "synthetic-persona-openai"},
    )

    def env(plugin, feed):
        source = ImporterSource(name=plugin, plugin=plugin, feed=feed, created_by=admin_user, persona=persona)
        return _importer_env(source)

    browser = env("importers_browser", "x_bookmarks")
    rss = env("importer_rss", "rss")
    exa = env("importer_search", "exa")
    assert browser["OPENAI_API_KEY"] == "synthetic-persona-openai"
    assert browser["ANTHROPIC_API_KEY"] == "synthetic-machine-anthropic"
    for unrelated in (rss, exa):
        assert "OPENAI_API_KEY" not in unrelated
    assert exa["EXA_SEARCH_API_KEY"] == "synthetic-machine-exa"

    catalog = get_plugin_catalog()
    provider_schema = discover_plugin_configs().get("opencode_providers", {})
    if "opencode_providers" in catalog:
        assert {"OPENAI_API_KEY", "ANTHROPIC_API_KEY"} <= set(provider_schema["properties"])
        dependencies = catalog.select(["browserharness"])
        assert "opencode_providers" in dependencies and "opencode" not in dependencies
        assert not dependencies["opencode_providers"].hooks
        assert "ANTHROPIC_API_KEY" not in rss
        assert "ANTHROPIC_API_KEY" not in exa
    else:
        assert not provider_schema
        assert rss["ANTHROPIC_API_KEY"] == "synthetic-machine-anthropic"


@pytest.mark.django_db
def test_persona_environment_reaches_importer_and_browser(client, api_headers):
    import os

    from archivebox.importers.catalog import get_importers
    from archivebox.importers.models import ImporterSource
    from archivebox.importers.service import _importer_env
    from archivebox.plugins.host import host
    from archivebox.tests.conftest import api_client_request

    response = api_client_request(
        client,
        "post",
        "/api/v1/personas/sync",
        headers=api_headers,
        payload={
            "extension_persona_id": "runtime-settings",
            "name": "runtime-settings",
            "settings": {"language": "fr-FR"},
            "cookies_txt": "# Netscape HTTP Cookie File\n",
            "auth_json": {"cookies": [], "origins": []},
        },
    )
    assert response.status_code == 200, response.content
    definition = next(
        item for item in get_importers().values() if item.auth == "persona" and not any(p.get("x-required") for p in item.fields.values())
    )
    response = api_client_request(
        client,
        "post",
        "/api/v1/importers/sources",
        headers=api_headers,
        payload={"plugin": definition.plugin, "feed": definition.feed, "persona_id": response.json()["persona"]["id"]},
    )
    assert response.status_code == 200, response.content
    source = ImporterSource.objects.get(pk=response.json()["id"])
    persona = source.persona
    assert persona and persona.COOKIES_FILE and persona.AUTH_STORAGE_FILE
    os.environ.update(BROWSER_LANGUAGE="en-US", COOKIES_FILE="", AUTH_STORAGE_FILE="")
    browser = host.browser_binding(persona_name=persona.name)["config"]
    importer = _importer_env(source)
    for values in (browser, importer):
        assert values["BROWSER_LANGUAGE"] == "en-US"
        assert values["ACTIVE_PERSONA"] == persona.name
        assert values["PERSONAS_DIR"] == str(persona.path.parent)
    assert importer["COOKIES_FILE"] == importer["AUTH_STORAGE_FILE"] == ""
    persona.refresh_from_db()
    assert persona.config and persona.config["BROWSER_LANGUAGE"] == "fr-FR"
