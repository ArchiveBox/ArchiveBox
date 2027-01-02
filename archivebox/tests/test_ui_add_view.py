from archivebox.tests import profile_stats, require, user_manager
import json
from abx_plugins.plugins.base.testing import install_binary_with_abxpkg
from abx_plugins.plugins.opencode.archivebox.host_cases import (
    test_add_view_hides_agent_link_when_opencode_is_disabled as test_add_view_hides_agent_link_when_opencode_is_disabled,
)


from asgiref.sync import async_to_sync

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.db import connection
from django.templatetags.static import static
from django.urls import reverse
from lxml.html import fromstring

from archivebox.config.common import ArchiveBoxConfig, get_config
from archivebox.config.url_presets import default_url_exclusions
from archivebox.core.models import Snapshot, Tag
from archivebox.crawls.models import Crawl
from archivebox.machine.models import Binary, Machine
from archivebox.personas.models import Persona
from archivebox.workers.runner import CrawlRunner, run_crawl
from archivebox.workers.models import RETRY_AT_MAX

pytestmark = pytest.mark.django_db

User = get_user_model()
WEB_HOST = "web.archivebox.localhost:5797"
ADMIN_HOST = "admin.archivebox.localhost:5797"


ADD_FORM_DEFAULTS = {
    "tag": "",
    "depth": "0",
    "max_urls": "0",
    "crawl_max_size": "0",
    "snapshot_max_size": "0",
    "url_filters_allowlist": "",
    "url_filters_denylist": "",
    "notes": "",
    "schedule": "",
    "persona": "Default",
    "permissions": "public",
    "start_paused": "",
    "config": "{}",
}


@pytest.fixture(autouse=True)
def initialized_persona(db):
    # Match init/server startup; rendering /add/ must no longer create DB rows.
    Persona.get_or_create_named("Anonymous", defaults={"config": {"PERMISSIONS": "public"}})
    return Persona.get_or_create_default()


@pytest.fixture
def admin_user(db):
    return user_manager().create_superuser(
        username="addviewadmin",
        email="addviewadmin@test.com",
        password="testpassword",
    )


@pytest.fixture
def public_add_enabled():
    return Machine.from_json({"config": {"PUBLIC_ADD_VIEW": True}})


@pytest.fixture
def add_staff():
    from django.contrib.auth.models import Permission

    user = user_manager().create_user("submitter", password="testpassword", is_staff=True)
    user.user_permissions.add(Permission.objects.get(content_type__app_label="crawls", codename="add_crawl"))
    return user


def test_empty_persona_binary_lookup_does_not_query_installed_binaries():
    from archivebox.plugins.discovery import discover_plugin_configs
    from archivebox.plugins.forms import build_required_binary_url_lookup

    plugin_configs = discover_plugin_configs()
    with CaptureQueriesContext(connection) as queries:
        assert build_required_binary_url_lookup(plugin_configs, []) == {}
    assert len(queries) == 0


def test_add_view_batches_binary_links_and_preserves_persona_path_selection(client, admin_user):
    machine = Machine.current()
    wget = install_binary_with_abxpkg("wget", binproviders="env,brew,apt")
    curl = install_binary_with_abxpkg("curl", binproviders="env,brew,apt")
    assert wget.loaded_abspath and curl.loaded_abspath
    wget_path = str(wget.loaded_abspath)
    curl_path = str(curl.loaded_abspath)
    older = Binary.objects.create(machine=machine, name="wget", abspath=wget_path, version="older")
    newest = Binary.objects.create(machine=machine, name="wget", abspath=wget_path, version="newer")
    exact_path = Binary.objects.create(machine=machine, name="custom-fetcher", abspath=curl_path, version="installed")
    empty = Binary.objects.create(machine=machine, name="wget", abspath="", version="")
    personas = {
        "Named": ("WGET", newest),
        "ExactPath": (curl_path, exact_path),
        "Basename": ("/not-installed/wget", newest),
        "Missing": ("missing-downloader", None),
    }
    for name, (value, _binary) in personas.items():
        Persona.objects.create(name=name, config={"WGET_BINARY": value})
    client.force_login(admin_user)
    with CaptureQueriesContext(connection) as queries:
        response = client.get(reverse("add"), HTTP_HOST=ADMIN_HOST)
    assert response.status_code == 200
    assert {"private", "no-store"} <= set(response["Cache-Control"].split(", "))
    assert set(response.context["persona_config_map"]) == {"Default"}
    binary_queries = [query for query in queries if 'FROM "machine_binary"' in query["sql"]]
    assert len(binary_queries) == 1, "The selected form and its persona links share installed Binary rows"
    for name, (_value, binary) in personas.items():
        with CaptureQueriesContext(connection) as queries:
            selected = client.get(reverse("add"), {"persona_config": name}, HTTP_HOST=ADMIN_HOST)
        assert selected.status_code == 200
        assert {"private", "no-store"} <= set(selected["Cache-Control"].split(", "))
        assert all(query["sql"].lstrip().upper().startswith("SELECT") for query in queries)
        assert len([query for query in queries if 'FROM "machine_binary"' in query["sql"]]) == 1
        url = selected.json()["binary_urls"]["WGET_BINARY"]
        if binary:
            assert binary.admin_change_url in url
            assert empty.admin_change_url not in url
        else:
            assert url == "/admin/environment/binaries/missing-downloader/"
    newest.abspath = ""
    newest.save(update_fields=["abspath"])
    for name, binary in (("Named", older), ("ExactPath", exact_path)):
        updated = client.get(reverse("add"), {"persona_config": name}, HTTP_HOST=ADMIN_HOST)
        assert updated.status_code == 200
        assert binary.admin_change_url in updated.json()["binary_urls"]["WGET_BINARY"]


def test_add_view_renders_tag_editor_and_url_filter_fields(client, add_staff, admin_user, public_add_enabled):
    client.force_login(add_staff)
    response = client.get(reverse("add"), HTTP_HOST=ADMIN_HOST)
    form = response.context["form"]

    assert response.status_code == 200
    assert response.context["can_override_crawl_config"] is False
    assert form.plugin_groups == []
    placeholder = form.fields["url"].widget.attrs["placeholder"]
    assert isinstance(placeholder, str)
    assert placeholder.startswith("Enter URL(s) to archive.")
    assert "https://example.com\n\nhttps://news.ycombinator.com" in placeholder
    assert {
        "url",
        "tag",
        "url_filters",
        "persona",
        "permissions",
        "depth",
        "max_urls",
        "crawl_max_size",
        "crawl_timeout",
        "timeout",
        "snapshot_max_size",
        "delete_after",
        "crawl_max_concurrent_snapshots",
        "start_paused",
        "notes",
    }.issubset(form.fields)
    assert b'name="url_filters_only_new"' in response.content
    assert b"Only new URLs" in response.content
    assert b"skip URLs you&#x27;ve previously saved" in response.content or b"skip URLs you've previously saved" in response.content


def test_add_view_admin_renders_plugin_settings(client, admin_user):
    client.force_login(admin_user)

    response = client.get(reverse("add"), HTTP_HOST=ADMIN_HOST)
    form = response.context["form"]

    assert response.status_code == 200
    assert response.context["can_override_crawl_config"] is True
    assert form.plugin_groups
    assert any(card["config_fields"] for group in form.plugin_groups for card in group["plugins"])
    assert b"Index only dry run" not in response.content
    assert b"Start Paused" in response.content
    assert "Source ↗</a>" in response.content.decode()
    assert 'href="https://plugins.archivebox.io/#screenshot"' in response.content.decode()
    assert "Docs ↗</a>" in response.content.decode()
    assert b"https://github.com/ArchiveBox/abx-plugins/tree/main/abx_plugins/plugins/" in response.content
    assert b"https://plugins.archivebox.io/#" in response.content
    assert not any(
        field["key"].endswith("_BINARY") for group in form.plugin_groups for card in group["plugins"] for field in card["config_fields"]
    )
    assert not any(
        field["key"] == f"{card['name'].upper()}_ENABLED"
        for group in form.plugin_groups
        for card in group["plugins"]
        for field in card["config_fields"]
    )
    exposed_config_keys = {field["key"] for group in form.plugin_groups for card in group["plugins"] for field in card["config_fields"]}
    assert not {key for key in exposed_config_keys if ArchiveBoxConfig.scope_for_key(key) == "crawl_execution"}
    assert (
        not {
            "ARCHIVE_DIR",
            "USERS_DIR",
            "PERSONAS_DIR",
            "CUSTOM_TEMPLATES_DIR",
        }
        & exposed_config_keys
    )
    assert b"plugin_config__chrome__CHROME_BINARY" not in response.content
    assert b"plugin_config__wget__WGET_ENABLED" not in response.content
    assert b'<option value="WGET_TIMEOUT">' in response.content
    assert b'<option value="OPENCODE_ENABLED">' not in response.content


def test_add_view_staff_user_cannot_override_raw_or_plugin_config(client):
    staff_user = user_manager().create_user(
        username="addviewstaff",
        email="addviewstaff@test.com",
        password="testpassword",
        is_staff=True,
        is_superuser=False,
    )
    from django.contrib.auth.models import Permission

    client.force_login(staff_user)
    assert client.get(reverse("add"), HTTP_HOST=ADMIN_HOST).status_code == 403
    staff_user.user_permissions.add(Permission.objects.get(content_type__app_label="crawls", codename="add_crawl"))
    response = client.get(reverse("add"), HTTP_HOST=ADMIN_HOST)
    assert response.status_code == 200
    assert response.context["can_override_crawl_config"] is False
    assert response.context["form"].plugin_groups == []
    assert b"plugin_config__wget__WGET_TIMEOUT" not in response.content
    assert b"Custom config overrides" not in response.content

    response = client.post(
        reverse("add"),
        data={
            **ADD_FORM_DEFAULTS,
            "url": "https://example.com/staff-config",
            "crawl_timeout": "0",
            "timeout": "60",
            "delete_after": "0",
            "crawl_max_concurrent_snapshots": "1",
            "schedule": "daily",
            "start_paused": "on",
            "main_plugins": ["wget"],
            "plugin_config__wget__WGET_TIMEOUT": "77",
            "config": '{"WGET_TIMEOUT": 77, "YTDLP_ARGS_EXTRA": ["--exec", "touch /tmp/owned"]}',
        },
        HTTP_HOST=ADMIN_HOST,
    )

    assert response.status_code == 302
    crawl = Crawl.objects.order_by("-created_at").first()
    assert crawl is not None
    assert crawl.created_by == staff_user
    assert crawl.status == Crawl.StatusChoices.QUEUED
    assert crawl.schedule is None
    assert crawl.config.get("PLUGINS", "") == ""
    assert crawl.config.get("WGET_TIMEOUT") != 77
    assert crawl.config.get("YTDLP_ARGS_EXTRA") != ["--exec", "touch /tmp/owned"]


def test_add_view_embeds_selected_persona_config_for_ui_hydration(client, admin_user, settings):
    client.force_login(admin_user)
    default_persona = Persona.get_or_create_default()
    user_agent = 'ArchiveBox Default Persona UA </script><b id="persona-user-agent">'
    default_persona.config = {
        "COOKIES_FILE": "/tmp/archivebox-default-cookies.txt",
        "USER_AGENT": user_agent,
        "OPENCODE_ENABLED": True,  # Obsolete saved setting must not hydrate the raw editor.
    }
    default_persona.save(update_fields=["config"])
    secret = "NOT_EXPOSED_IN_ALTERNATE_PERSONA_SETTINGS"
    Persona.objects.create(
        name="Private",
        created_by=admin_user,
        config={
            "WGET_TIMEOUT": 88,
            "SAVE_WGET": False,
            "CHROME_HEADLESS": False,
            "COOKIES_FILE": "/tmp/archivebox-private-cookies.txt",
            "TWOCAPTCHA_API_KEY": secret,
        },
    )

    response = client.get(reverse("add"), HTTP_HOST=ADMIN_HOST)
    assert response.status_code == 200
    persona_config_map = response.context["persona_config_map"]
    assert "OPENCODE_ENABLED" not in persona_config_map["Default"]["config"]
    assert persona_config_map["Default"]["config"]["USER_AGENT"] == user_agent
    assert persona_config_map["Default"]["effective_config"]["YTDLP_COOKIES_FILE"] == "/tmp/archivebox-default-cookies.txt"
    assert set(persona_config_map) == {"Default"}
    alternate = client.get(reverse("add"), {"persona_config": "Private"}, HTTP_HOST=ADMIN_HOST)
    assert alternate.status_code == 200
    assert secret.encode() not in alternate.content
    alternate_config = alternate.json()
    assert alternate_config["effective_config"]["YTDLP_COOKIES_FILE"] == "/tmp/archivebox-private-cookies.txt"
    assert alternate_config["effective_config"]["WGET_ENABLED"] is False
    assert "SAVE_WGET" not in alternate_config["config"]
    assert alternate_config["config"]["WGET_TIMEOUT"] == 88

    document = fromstring(response.content)
    config = document.get_element_by_id("add-persona-config")
    assert config.tag == "script"
    assert config.get("type") == "application/json"
    assert not document.xpath('//*[@id="persona-user-agent"]')
    payload = json.loads(config.text)
    reconstructed = {
        name: {
            "config": entry["config"],
            **{field: {**common, **entry[field]} for field, common in payload["common"].items()},
        }
        for name, entry in payload["personas"].items()
    }
    assert reconstructed == persona_config_map
    assert document.xpath("//head/script[@defer]/@src").count(static("add.js")) == 1
    assert [href for href in document.xpath("//head/link/@href") if "/add.css" in href] == [static("add.css")]
    for asset in ("add.css", "add.js", "add-input-handoff.js"):
        static_response = client.head(static(asset), HTTP_HOST=ADMIN_HOST)
        assert static_response.status_code == 200
        assert static_response["Cache-Control"] == "public, max-age=31536000, immutable"

    unknown = client.get(reverse("add"), {"persona": "Missing"}, HTTP_HOST=ADMIN_HOST)
    assert unknown.status_code == 200
    assert unknown.context["form"]["persona"].value() == "Default"
    assert set(unknown.context["persona_config_map"]) == {"Default"}

    settings.CUSTOM_TEMPLATES_ENABLED = True
    eager = client.get(reverse("add"), HTTP_HOST=ADMIN_HOST)
    assert eager.status_code == 200
    anonymous = client.get(reverse("add"), {"persona_config": "Anonymous"}, HTTP_HOST=ADMIN_HOST)
    assert anonymous.status_code == 200
    assert json.loads(eager.context["persona_config_map_json"]) == {
        **persona_config_map,
        "Private": alternate.json(),
        "Anonymous": anonymous.json(),
    }


def test_add_view_public_only_lists_public_personas(client, add_staff, admin_user, public_add_enabled):
    client.force_login(add_staff)
    secret_value = "SHOULD_NOT_LEAK_PUBLIC_PERSONA_SECRET"
    default_persona = Persona.get_or_create_default()
    default_persona.config = {"PERMISSIONS": "public", "NODE_BINARY": "/secret/node", "TWOCAPTCHA_API_KEY": secret_value}
    default_persona.save(update_fields=["config"])
    Persona.objects.create(name="Unlisted", created_by=admin_user, config={"PERMISSIONS": "unlisted"})
    Persona.objects.create(name="Private", created_by=admin_user, config={"PERMISSIONS": "private"})

    response = client.get(reverse("add"), HTTP_HOST=ADMIN_HOST)
    form = response.context["form"]
    persona_config_map = response.context["persona_config_map"]

    assert response.status_code == 200
    assert set(form.fields["persona"].queryset.values_list("name", flat=True)) == {"Anonymous", "Default"}
    assert secret_value.encode() not in response.content
    assert set(persona_config_map.keys()) == {"Default"}
    assert form["persona"].value() == "Default"
    selected = client.get(reverse("add"), {"persona_config": "Default"}, HTTP_HOST=ADMIN_HOST)
    assert selected.status_code == 200
    assert (
        selected.json() == client.get(reverse("add"), {"persona": "Default"}, HTTP_HOST=ADMIN_HOST).context["persona_config_map"]["Default"]
    )
    assert {"NODE_BINARY", "TWOCAPTCHA_API_KEY"}.isdisjoint(selected.json()["effective_config"])
    for name in ("Unlisted", "Private", "Missing"):
        hidden = client.get(reverse("add"), {"persona_config": name}, HTTP_HOST=ADMIN_HOST)
        assert hidden.status_code == 404
        assert hidden.json() == {}
        assert {"private", "no-store"} <= set(hidden["Cache-Control"].split(", "))
    assert secret_value.encode() not in selected.content


def test_add_view_persona_cookie_visibility_and_explicit_selection(client, add_staff, admin_user, public_add_enabled, settings):
    client.force_login(add_staff)
    from urllib.parse import quote

    name = "café & News %"
    max_length_name = "定" * 64
    Persona.objects.create(name=name, config={"PERMISSIONS": "private", "TIMEOUT": 71})
    Persona.objects.create(name="Public Reader", config={"PERMISSIONS": "public", "TIMEOUT": 81})
    Persona.objects.create(name=max_length_name, config={"PERMISSIONS": "public", "TIMEOUT": 91})
    client.cookies["archivebox_add_persona"] = quote(name)
    add_url = reverse("add")
    assert client.get(add_url, HTTP_HOST=ADMIN_HOST).context["form"]["persona"].value() == "Default"
    assert client.get(add_url, {"persona": "Public Reader"}, HTTP_HOST=ADMIN_HOST).context["form"]["persona"].value() == "Public Reader"
    client.force_login(admin_user)
    saved = client.get(add_url, HTTP_HOST=ADMIN_HOST)
    assert saved.context["form"]["persona"].value() == name
    assert saved.context["form"]["timeout"].value() == 71
    explicit = client.get(add_url, {"persona": "Public Reader"}, HTTP_HOST=ADMIN_HOST)
    assert explicit.context["form"]["persona"].value() == "Public Reader"
    missing = client.get(add_url, {"persona": "Missing"}, HTTP_HOST=ADMIN_HOST)
    assert missing.context["form"]["persona"].value() == "Default"

    invalid = client.post(add_url, {**ADD_FORM_DEFAULTS, "url": "Missing URL", "persona": "Public Reader"}, HTTP_HOST=ADMIN_HOST)
    assert "url" in invalid.context["form"].errors
    assert invalid.context["form"]["persona"].value() == "Public Reader"

    client.cookies["archivebox_add_persona"] = quote(max_length_name)
    max_length = client.get(add_url, HTTP_HOST=ADMIN_HOST)
    assert max_length.context["form"]["persona"].value() == max_length_name
    assert max_length.context["form"]["timeout"].value() == 91
    client.cookies["archivebox_add_persona"] = quote(name)
    settings.CUSTOM_TEMPLATES_ENABLED = True
    custom = client.get(add_url, HTTP_HOST=ADMIN_HOST)
    assert custom.context["form"]["persona"].value() == name
    assert name in json.loads(custom.context["persona_config_map_json"])

    for value in ("%FF", "x" * 65, "%41" * 257):
        client.cookies["archivebox_add_persona"] = value
        with CaptureQueriesContext(connection) as queries:
            rejected = client.get(add_url, HTTP_HOST=ADMIN_HOST)
        assert rejected.context["form"]["persona"].value() == "Default"
        assert "x" * 65 not in "".join(query["sql"] for query in queries)
        assert "A" * 257 not in "".join(query["sql"] for query in queries)


def test_public_add_does_not_resolve_hidden_plugin_settings(client, add_staff, admin_user, public_add_enabled):
    client.force_login(add_staff)
    import cProfile

    persona = Persona.objects.create(
        name="Public profile",
        created_by=admin_user,
        config={"PERMISSIONS": "public", "TIMEOUT": 123, "CRAWL_MAX_CONCURRENT_SNAPSHOTS": 2, "ONLY_NEW": False},
    )
    effective = get_config(persona=persona)
    public_keys = {"CRAWL_AFFINITY", "CRAWL_MAX_CONCURRENT_SNAPSHOTS", "DELETE_AFTER", "ONLY_NEW", "PERMISSIONS", "TIMEOUT"}
    profiler = cProfile.Profile()
    response = profiler.runcall(client.get, reverse("add"), HTTP_HOST=ADMIN_HOST)
    assert response.status_code == 200
    assert response.context["form"].plugin_groups == []
    alternate = profiler.runcall(client.get, reverse("add"), {"persona_config": persona.name}, HTTP_HOST=ADMIN_HOST)
    assert alternate.status_code == 200
    assert alternate.json()["effective_config"] == {key: effective[key] for key in public_keys}
    assert response.context["required_search_plugin"] == f"search_backend_{effective.SEARCH_BACKEND_ENGINE}"
    assert response.context["FOOTER_INFO"] == effective.FOOTER_INFO
    calls = sum(stats[1] for (_filename, _line, name), stats in profile_stats(profiler).items() if name == "resolve_plugin_configs")
    assert calls == 0, f"Public Add resolved hidden plugin settings {calls} times"


def test_persona_config_grid_allows_binary_fields(client, admin_user):
    client.force_login(admin_user)
    persona = Persona.objects.create(name="Binary Persona", created_by=admin_user)

    response = client.get(
        reverse("admin:personas_persona_change", args=[persona.pk]),
        HTTP_HOST=ADMIN_HOST,
    )

    assert response.status_code == 200
    assert b"plugin_config__chrome__CHROME_BINARY" in response.content
    assert b"plugin_config__wget__WGET_ENABLED" in response.content


def test_add_view_hides_search_backend_plugins(client, add_staff, public_add_enabled):
    client.force_login(add_staff)
    public_add_enabled.config["SEARCH_BACKEND_ENGINE"] = "sqlite"
    public_add_enabled.save(update_fields=["config"])

    response = client.get(reverse("add"), HTTP_HOST=ADMIN_HOST)
    form = response.context["form"]

    assert response.status_code == 200
    assert form.plugin_groups == []


def test_add_view_rejects_fractional_crawl_size_before_creation(client, admin_user):
    client.force_login(admin_user)
    count = Crawl.objects.count()
    response = client.post(
        reverse("add"),
        data={**ADD_FORM_DEFAULTS, "url": "https://example.com/fractional-size", "crawl_max_size": "0.5"},
        HTTP_HOST=ADMIN_HOST,
    )
    assert "whole number of bytes" in str(response.context["form"].errors["crawl_max_size"])
    assert Crawl.objects.count() == count


def test_add_view_previews_feed_items(client, admin_user, cached_abxpkg_lib_dir):
    from archivebox.plugins.discovery import get_plugin_catalog
    from archivebox.tests.conftest import resolve_abxpkg_binary_env

    # Add previews use installed tools only. A clean runner has no parser dependencies yet.
    parsers = [plugin.path / "config.json" for plugin in get_plugin_catalog().values() if plugin.config.x_accepts_internal_input]
    resolve_abxpkg_binary_env(cached_abxpkg_lib_dir, deps_from=parsers)
    client.force_login(admin_user)
    # The feed URL and the comments link are both in the source. Only the
    # article link is a Snapshot emitted by the feed parser.
    source = """<?xml version="1.0" encoding="UTF-8"?>
<!-- Hacker News -->
<rss version="2.0">
<channel>
<title>Hacker News</title>
<link>https://news.ycombinator.com/</link>
<description>Links for the intellectually curious, ranked by readers.</description>
<item>
<title>River-1-Base: 2.66T-parameter open-weight model</title>
<link>https://river.ai/river-1-base</link>
<pubDate>Thu, 31 Dec 2026 18:35:42 +0000</pubDate>
<comments>https://news.ycombinator.com/item?id=51136885</comments>
<description>
<![CDATA[<a href="https://news.ycombinator.com/item?id=51136885">Comments</a>]]>
</description>
</item>
</channel>
</rss>"""
    preview = client.post(reverse("add"), {"preview": "1", "url": source}, HTTP_HOST=ADMIN_HOST)
    assert preview.json() == {"format": "rss", "urls": ["https://river.ai/river-1-base"]}
    assert not Crawl.objects.exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("parser", ["auto", "netscape", "disabled"])
def test_add_view_respects_parser_overrides(client, admin_user, httpserver, parser):
    client.force_login(admin_user)
    httpserver.expect_request("/bookmark").respond_with_data("<title>Bookmark</title>", content_type="text/html")
    bookmark = httpserver.url_for("/bookmark")
    source = f"""<!DOCTYPE NETSCAPE-Bookmark-file-1>
<DL><p>
<DT><A HREF="{bookmark}" ADD_DATE="1700000000">Bookmark</A>
<DD>See also {httpserver.url_for("/note")}
</DL><p>
"""
    # A capture selection masks every parser flag in the runtime config.
    # Automatic detection must still preserve the two explicit exclusions.
    config = {"PARSE_HTML_URLS_ENABLED": False, "PARSE_TXT_URLS_ENABLED": False} if parser == "auto" else {"PARSER": parser}
    if parser == "disabled":
        from archivebox.plugins.discovery import get_plugin_catalog

        config = {plugin.enabled_key: False for plugin in get_plugin_catalog().values() if plugin.config.x_accepts_internal_input}
    expected = [] if parser == "disabled" else [bookmark]
    data = {**ADD_FORM_DEFAULTS, "url": source, "main_plugins": ["wget"], "config": json.dumps(config)}
    preview = client.post(reverse("add"), {**data, "preview": "1"}, HTTP_HOST=ADMIN_HOST)
    assert preview.json()["urls"] == expected
    response = client.post(reverse("add"), data, HTTP_HOST=ADMIN_HOST)
    assert response.status_code == 302, response.context["form"].errors
    crawl = Crawl.objects.get()
    assert crawl.config["PLUGINS"] == "wget"
    run_crawl(str(crawl.pk), show_progress=False)
    assert list(crawl.snapshot_set.values_list("url", flat=True)) == expected


def test_add_view_preserves_escaped_json_urls(client, admin_user):
    client.force_login(admin_user)
    url = "https://www.brendangregg.com/blog//2026-12-29/performance-prompts.html"
    source = json.dumps([{"title": "Performance Prompts", "url": url, "tags": ["performance engineering"]}]).replace("/", r"\/")
    preview = client.post(reverse("add"), {"preview": "1", "url": source}, HTTP_HOST=ADMIN_HOST)
    assert preview.json()["urls"] == [url]
    response = client.post(reverse("add"), {**ADD_FORM_DEFAULTS, "url": source, "permissions": "private"}, HTTP_HOST=ADMIN_HOST)
    assert response.status_code == 302
    assert Crawl.objects.get().urls == source


def test_add_view_creates_crawl_with_tag_and_url_filter_overrides(client, admin_user):
    client.force_login(admin_user)

    response = client.post(
        reverse("add"),
        data={
            **ADD_FORM_DEFAULTS,
            "url": "https://example.com\nhttps://cdn.example.com/asset.js",
            "tag": "alpha,beta",
            "depth": "1",
            "max_urls": "3",
            "crawl_max_size": "45mb",
            "crawl_timeout": "120",
            "timeout": "1.5m",
            "snapshot_max_size": "5mb",
            "delete_after": "2h",
            "crawl_max_concurrent_snapshots": "5",
            "url_filters_allowlist": "example.com\n*.example.com",
            "url_filters_denylist": "cdn.example.com",
            "url_filters_only_new": "1",
            "notes": "Created from /add/",
        },
        HTTP_HOST=ADMIN_HOST,
    )

    assert response.status_code == 302, response.context["form"].errors if response.context else response.content.decode()

    crawl = Crawl.objects.order_by("-created_at").first()
    assert crawl is not None
    assert crawl.tags_str == "alpha,beta"
    assert crawl.notes == "Created from /add/"
    assert crawl.config["CRAWL_MAX_URLS"] == 3
    assert crawl.config["CRAWL_MAX_SIZE"] == 45 * 1024 * 1024
    assert crawl.config["CRAWL_TIMEOUT"] == 120
    assert crawl.config["TIMEOUT"] == 90
    assert crawl.config["SNAPSHOT_MAX_SIZE"] == 5 * 1024 * 1024
    assert crawl.config["DELETE_AFTER"] == "2h"
    assert crawl.delete_at is not None
    assert crawl.config["CRAWL_MAX_CONCURRENT_SNAPSHOTS"] == 5
    assert crawl.config["URL_ALLOWLIST"] == "example.com\n*.example.com"
    assert crawl.config["URL_DENYLIST"] == "cdn.example.com"
    assert crawl.config["ONLY_NEW"] is True


@pytest.mark.parametrize("concurrency", [None, "", "0", "3", "-1"])
def test_add_view_preserves_automatic_concurrency(client, add_staff, public_add_enabled, concurrency):
    client.force_login(add_staff)
    data = {**ADD_FORM_DEFAULTS, "url": "https://example.com/automatic-concurrency"}
    if concurrency is not None:
        data["crawl_max_concurrent_snapshots"] = concurrency

    response = client.post(reverse("add"), data=data, HTTP_HOST=ADMIN_HOST)

    if concurrency == "-1":
        assert response.status_code == 200
        error = response.context["form"].errors.as_data()["crawl_max_concurrent_snapshots"][0]
        assert error.code == "min_value"
        assert not Crawl.objects.exists()
        return

    assert response.status_code == 302, response.context["form"].errors if response.context else response.content.decode()
    crawl = Crawl.objects.get(urls=data["url"])
    assert get_config(crawl=crawl).CRAWL_MAX_CONCURRENT_SNAPSHOTS == (int(concurrency) if concurrency not in (None, "") else 2)


@pytest.mark.django_db(transaction=True)
def test_add_view_persona_switch_restores_automatic_concurrency(public_add_enabled, live_server, browser_runtime, add_staff, admin_user):
    from concurrent.futures import ThreadPoolExecutor
    from urllib.parse import quote, quote_plus, urlsplit

    from playwright.sync_api import expect, sync_playwright

    port = urlsplit(live_server.url).port
    public_add_enabled.config.update(BASE_URL=f"http://archivebox.localhost:{port}", DEFAULT_PERSONA="Anonymous")
    public_add_enabled.save(update_fields=["config"])
    Persona.objects.filter(name="Anonymous").update(config={"PERMISSIONS": "public", "CRAWL_MAX_CONCURRENT_SNAPSHOTS": 0})
    limited = "Research & café %"
    Persona.objects.create(name=limited, config={"PERMISSIONS": "public", "CRAWL_MAX_CONCURRENT_SNAPSHOTS": 3})
    unavailable = Persona.objects.create(name="Unavailable", config={"PERMISSIONS": "public"})

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=[*browser_runtime["chrome_args"], "--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
        )
        page = browser.new_page()
        persona_requests = []
        page.on("request", lambda request: persona_requests.append(request.url) if "persona_config=" in request.url else None)
        add_url = f"http://admin.archivebox.localhost:{port}/add/"
        page.goto(f"http://admin.archivebox.localhost:{port}/admin/login/?next=/add/")
        page.fill("#id_username", add_staff.username)
        page.locator('[name="password"]').fill("testpassword")
        page.get_by_role("button", name="Log in", exact=True).click()
        page.goto(add_url)
        persona = page.locator('select[name="persona"]')
        concurrency = page.locator('input[name="crawl_max_concurrent_snapshots"]')
        expect(concurrency).to_have_value("0")
        assert not persona_requests
        alternate_query = f"?persona_config={quote_plus(limited)}"
        with page.expect_response(lambda response: response.url.endswith(alternate_query)) as alternate:
            persona.select_option(limited)
        assert alternate.value.status == 200
        expect(concurrency).to_have_value("3")
        [preference] = [cookie for cookie in page.context.cookies(add_url) if require(cookie.get("name")) == "archivebox_add_persona"]
        assert require(preference.get("value")) == quote(limited, safe="")
        assert require(preference.get("path")) == "/add/"
        assert require(preference.get("domain")) == "admin.archivebox.localhost"
        assert require(preference.get("sameSite")) == "Lax"
        assert not any(
            require(cookie.get("name")) == "archivebox_add_persona"
            for cookie in page.context.cookies(add_url.removesuffix("/add/") + "/admin/")
        )
        navigation = page.reload()
        assert navigation is not None
        document = fromstring(navigation.body())
        assert document.xpath('//select[@name="persona"]/option[@selected]/@value') == [limited]
        assert document.xpath('//input[@name="crawl_max_concurrent_snapshots"]/@value') == ["3"]
        expect(persona).to_have_value(limited)
        expect(concurrency).to_have_value("3")
        assert len(persona_requests) == 1

        # Old localStorage-only visits, or browsers discarding the cookie,
        # still resolve the saved selection and write the preference on success.
        page.context.clear_cookies(name="archivebox_add_persona")
        with page.expect_response(lambda response: response.url.endswith(alternate_query)):
            page.reload()
        expect(concurrency).to_have_value("3")
        assert any(require(cookie.get("name")) == "archivebox_add_persona" for cookie in page.context.cookies(add_url))
        persona.select_option("Anonymous")
        expect(concurrency).to_have_value("0")
        expect(concurrency).to_have_attribute("min", "0")
        assert concurrency.evaluate("input => input.checkValidity()")
        assert len(persona_requests) == 2

        # Existing options can become unavailable after the form was opened.
        unavailable.config = {"PERMISSIONS": "private"}
        with ThreadPoolExecutor(max_workers=1) as db_thread:
            db_thread.submit(unavailable.save, update_fields=["config"]).result()
        url_field = page.get_by_role("textbox", name="URLs:", exact=True)
        url = "https://news.ycombinator.com/"
        url_field.fill(url)
        with page.expect_response(lambda response: response.url.endswith("?persona_config=Unavailable")) as hidden:
            persona.select_option("Unavailable")
        assert hidden.value.status == 404
        expect(page.locator("#add-persona-status")).to_contain_text("Could not load persona settings.")
        expect(persona).to_have_value("Anonymous")
        expect(concurrency).to_have_value("0")
        expect(url_field).to_have_value(url)

        # Revert immediately while a real request is outstanding. No request
        # from the previous choice may submit the form or reapply its defaults.
        pending = persona.evaluate(
            """(select, alternate) => {
                const form = select.form;
                const change = value => {
                    select.value = value;
                    select.dispatchEvent(new Event('change', {bubbles: true}));
                };
                change(alternate);
                form.requestSubmit();
                const result = {
                    personaBusy: select.getAttribute('aria-busy'),
                    settingLocked: form.elements.crawl_max_concurrent_snapshots.closest('[inert]') !== null,
                    urlLocked: form.elements.url.inert,
                    submitted: form.style.display === 'none',
                };
                change('Anonymous');
                return result;
            }""",
            limited,
        )
        assert pending == {"personaBusy": "true", "settingLocked": True, "urlLocked": False, "submitted": False}
        expect(persona).to_have_value("Anonymous")
        expect(concurrency).to_have_value("0")
        submit = page.get_by_role("button", name="Save pages", exact=True)
        expect(submit).to_be_enabled()
        url_field.fill("This text needs a URL.")
        page.locator(".crawl-options > summary").filter(has_text="Crawl limits").click()
        page.locator('.crawl-limit-field:has([name="crawl_max_concurrent_snapshots"]) > summary').click()
        page.locator("#id_crawl_max_concurrent_snapshots").fill("4")

        def is_add_submission(response):
            return response.request.is_navigation_request() and response.request.method == "POST" and response.url.endswith("/add/")

        with page.expect_response(is_add_submission) as invalid:
            submit.click()
        assert invalid.value.status == 200
        expect(page.get_by_text("Enter at least one valid URL.", exact=True)).to_be_visible()
        expect(persona).to_have_value("Anonymous")
        expect(concurrency).to_have_value("4")
        expect(url_field).to_have_value("This text needs a URL.")

        url_field.fill(url)
        with page.expect_response(is_add_submission) as submitted:
            submit.click()
        assert submitted.value.status == 302
        browser.close()
    assert Crawl.objects.get(urls=url).persona.name == "Anonymous"


@pytest.mark.django_db(transaction=True)
def test_add_view_linked_persona_config_wins_over_saved_persona(public_add_enabled, live_server, browser_runtime, admin_user):
    from urllib.parse import urlsplit

    from playwright.sync_api import expect, sync_playwright

    port = urlsplit(live_server.url).port
    public_add_enabled.config["BASE_URL"] = f"http://archivebox.localhost:{port}"
    public_add_enabled.save(update_fields=["config"])
    Persona.objects.create(name="Saved", config={"PERMISSIONS": "private", "CRAWL_MAX_CONCURRENT_SNAPSHOTS": 3, "TIMEOUT": 23})
    Persona.objects.create(
        name="Linked",
        config={"PERMISSIONS": "public", "CRAWL_MAX_CONCURRENT_SNAPSHOTS": 5, "TIMEOUT": 61, "PLUGINS": "wget"},
    )

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=[*browser_runtime["chrome_args"], "--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
        )
        page = browser.new_page()
        base = f"http://admin.archivebox.localhost:{port}/add/"
        page.goto(f"http://admin.archivebox.localhost:{port}/admin/login/?next=/add/")
        page.locator('[name="username"]').fill(admin_user.username)
        page.locator('[name="password"]').fill("testpassword")
        page.get_by_role("button", name="Log in", exact=True).click()
        page.goto(base)
        persona_requests = []
        page.on("request", lambda request: persona_requests.append(request.url) if "persona_config=" in request.url else None)
        page.locator('select[name="persona"]').select_option("Saved")
        expect(page.locator('input[name="timeout"]')).to_have_value("23")
        # A persona swap rebuilds both numeric controls in place. Durations
        # keep their canonical value in a hidden field beside the unit picker.
        rows = page.locator("#id_config_rows")
        expect(rows.locator('input[type="number"]')).to_have_count(2)
        expect(rows.locator('.kv-value[type="number"]')).to_have_value("3")
        expect(rows.locator(".config-quantity-value")).to_have_value("23")
        expect(rows.locator(".config-quantity-unit")).to_have_value("s")
        saved_config = json.loads(page.locator('input[name="config"]').input_value())
        assert saved_config["TIMEOUT"] == 23
        assert saved_config["CRAWL_MAX_CONCURRENT_SNAPSHOTS"] == 3
        assert page.evaluate("JSON.parse(localStorage.getItem('archivebox_add_form_state')).persona") == "Saved"
        saved = page.reload()
        assert saved is not None
        assert fromstring(saved.body()).xpath('//select[@name="persona"]/option[@selected]/@value') == ["Saved"]
        page.get_by_role("textbox", name="URLs:", exact=True).fill("https://lobste.rs/")
        expect(page.locator("#url-counter")).to_have_text("1 URL detected")
        assert len(persona_requests) == 1
        page.goto(base + "?persona=Linked&crawl_max_concurrent_snapshots=7")
        expect(page.locator('select[name="persona"]')).to_have_value("Linked")
        expect(page.locator('input[name="timeout"]')).to_have_value("61")
        expect(page.locator('input[name="crawl_max_concurrent_snapshots"]')).to_have_value("7")
        assert any(
            require(cookie.get("name")) == "archivebox_add_persona" and require(cookie.get("value")) == "Linked"
            for cookie in page.context.cookies(base)
        )
        config = page.locator('input[name="config"]')
        assert json.loads(config.input_value())["TIMEOUT"] == 61
        assert "PLUGINS" not in json.loads(config.input_value())
        page.locator(".crawl-options > summary").filter(has_text="Crawl plugins").click()
        wget = page.get_by_role("switch", name="Enable wget from sidebar", exact=True)
        expect(wget).to_be_checked()
        wget.uncheck()
        expect(wget).not_to_be_checked()
        assert "PLUGINS" not in json.loads(config.input_value())
        expect(page.locator('input.kv-key[value="PLUGINS"]')).to_have_count(0)
        page.locator(".crawl-options > summary").filter(has_text="Crawl limits").click()
        page.locator('.crawl-limit-field:has([name="timeout"]) > summary').click()
        page.locator("#id_timeout").fill("17")
        page.get_by_role("button", name="👤 Linked", exact=True).click()
        expect(page.locator('input[name="timeout"]')).to_have_value("61")
        expect(page.locator("#id_timeout")).to_have_value("61")
        expect(wget).to_be_checked()
        browser.close()


def _csrf_test_add_data(url: str) -> dict[str, str]:
    return {
        **ADD_FORM_DEFAULTS,
        "url": url,
        "crawl_timeout": "0",
        "timeout": "",
        "delete_after": "0",
        "crawl_max_concurrent_snapshots": "1",
    }


def test_add_view_rejects_authenticated_post_without_csrf_token(admin_user):
    client = Client(enforce_csrf_checks=True)
    client.force_login(admin_user)

    response = client.post(reverse("add"), data=_csrf_test_add_data("https://example.com/csrf"), HTTP_HOST=ADMIN_HOST)

    assert response.status_code == 403
    assert not Crawl.objects.filter(urls__contains="example.com/csrf").exists()


def test_public_add_view_requires_staff_and_csrf(public_add_enabled, add_staff):
    client = Client(enforce_csrf_checks=True)

    reader = Persona.objects.create(name="Reader", config={"PERMISSIONS": "public", "TIMEOUT": 83})
    private = Persona.objects.create(name="Private", config={"PERMISSIONS": "private"})
    before = dict(Persona.objects.values_list("pk", "config"))
    data = {
        **_csrf_test_add_data("https://example.com/public-add"),
        "tag": "reading,weekly",
        "persona": reader.name,
        "config": json.dumps({"DEFAULT_PERSONA": private.name, "WGET_TIMEOUT": 73}),
        "plugin_config__wget__WGET_TIMEOUT": "73",
    }
    assert client.post(reverse("add"), data=data, HTTP_HOST=WEB_HOST).status_code == 403
    assert client.post(reverse("add"), data=data, HTTP_HOST=ADMIN_HOST).status_code == 403
    assert not Crawl.objects.exists()
    client.force_login(add_staff)
    page = client.get(reverse("add"), HTTP_HOST=ADMIN_HOST)
    data["csrfmiddlewaretoken"] = fromstring(page.content).xpath('//input[@name="csrfmiddlewaretoken"]/@value')[0]
    rejected = client.post(reverse("add"), data={**data, "persona": private.name}, HTTP_HOST=ADMIN_HOST)
    assert rejected.status_code == 200
    assert "persona" in rejected.context["form"].errors
    assert not Crawl.objects.filter(urls__contains="example.com/public-add").exists()

    response = client.post(reverse("add"), data=data, HTTP_HOST=ADMIN_HOST)
    assert response.status_code == 302
    crawl = Crawl.objects.get(urls__contains="example.com/public-add")
    assert crawl.tags_str == "reading,weekly"
    assert crawl.persona_id == reader.id
    assert crawl.config["TIMEOUT"] == 83
    assert crawl.config.get("WGET_TIMEOUT") != 73
    assert dict(Persona.objects.values_list("pk", "config")) == before


def test_add_view_sanitizes_crawl_notes_before_safe_update(client, admin_user):
    client.force_login(admin_user)
    malicious_notes = "</script><script id=add-notes-xss>window.__archivebox_add_notes_xss__=1</script>"

    response = client.post(
        reverse("add"),
        data={
            **ADD_FORM_DEFAULTS,
            "url": "https://example.com/notes-xss",
            "max_urls": "1",
            "crawl_timeout": "0",
            "timeout": "",
            "delete_after": "0",
            "crawl_max_concurrent_snapshots": "1",
            "notes": malicious_notes,
        },
        HTTP_HOST=ADMIN_HOST,
    )

    assert response.status_code == 302, response.context["form"].errors if response.context else response.content.decode()
    crawl = Crawl.objects.order_by("-created_at").first()
    assert crawl is not None
    assert crawl.notes == "window.__archivebox_add_notes_xss__=1"
    assert "<script" not in crawl.notes
    assert "</script>" not in crawl.notes


def test_add_view_unchecked_only_new_sets_crawl_override(client, admin_user):
    client.force_login(admin_user)

    response = client.post(
        reverse("add"),
        data={
            **ADD_FORM_DEFAULTS,
            "url": "https://example.com/rearchive",
        },
        HTTP_HOST=ADMIN_HOST,
    )

    assert response.status_code == 302, response.context["form"].errors if response.context else response.content.decode()
    crawl = Crawl.objects.order_by("-created_at").first()
    assert crawl is not None
    assert crawl.config["ONLY_NEW"] is False


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("authenticated", [False, True])
def test_add_view_local_path_tokens_never_import_file_contents(client, admin_user, public_add_enabled, tmp_path, authenticated, add_staff):
    # #1918 mixed a genuine URL with local paths. A URL-only assertion misses
    # disclosure in saved source text, so inspect both parser outputs and files.
    secret = tmp_path / "private-source.txt"
    secret_content = "local-file-canary-1918\nhttps://example.com/private-canary\n"
    secret.write_text(secret_content)
    submitted = f"https://example.com/safe\n{secret}\n{secret.as_uri()}\n{secret.name}\nC:\\private.txt\n\\\\server\\share\\private.txt"
    if authenticated:
        client.force_login(admin_user)
    else:
        assert client.post(reverse("add"), data={**ADD_FORM_DEFAULTS, "url": submitted}, HTTP_HOST=WEB_HOST).status_code == 302
        assert not Crawl.objects.exists()
        client.force_login(add_staff)
    response = client.post(
        reverse("add"),
        data={**ADD_FORM_DEFAULTS, "url": submitted},
        HTTP_HOST=ADMIN_HOST,
    )
    assert response.status_code == 302, response.content
    crawl = Crawl.objects.latest("created_at")
    assert crawl.urls == submitted
    run_crawl(str(crawl.pk), selected_plugins=["parse_txt_urls"], show_progress=False)
    crawl.refresh_from_db()
    assert crawl.status == Crawl.StatusChoices.SEALED
    assert set(crawl.snapshot_set.values_list("url", flat=True)) == {"https://example.com/safe"}
    source = crawl.output_dir / "input" / "staticfile" / "stdin.txt"
    assert source.read_text() == submitted
    for saved in crawl.output_dir.rglob("*"):
        if saved.is_file():
            assert b"local-file-canary-1918" not in saved.read_bytes(), saved
    assert secret.read_text() == secret_content


# The runner prepares payloads on a separate DB connection, as in the real server.
@pytest.mark.django_db(transaction=True)
def test_add_view_selected_persona_wins_over_stale_config_override(client, admin_user):
    client.force_login(admin_user)
    private_persona = Persona.objects.create(name="Private", created_by=admin_user)
    private_persona.ensure_dirs()
    private_cookies_file = private_persona.path / "cookies.txt"
    private_cookies_file.write_text("# Private cookies\n", encoding="utf-8")

    response = client.post(
        reverse("add"),
        data={
            **ADD_FORM_DEFAULTS,
            "url": "https://example.com/private",
            "url_filters_only_new": "1",
            "persona": "Private",
            "permissions": "unlisted",
            "config": '{"DEFAULT_PERSONA": "Default", "PERMISSIONS": "public"}',
        },
        HTTP_HOST=ADMIN_HOST,
    )

    assert response.status_code == 302, response.context["form"].errors if response.context else response.content.decode()

    crawl = Crawl.objects.order_by("-created_at").first()
    assert crawl is not None
    assert crawl.persona_id == private_persona.id
    assert "ACTIVE_PERSONA" not in crawl.config
    assert crawl.resolve_persona() == private_persona
    runner = CrawlRunner(crawl, selected_plugins=["title"], show_progress=False)
    snapshot_ids = async_to_sync(runner.load)()
    snapshot = crawl.snapshot_set.get(id=snapshot_ids[0], url="https://example.com/private")
    runtime_config = async_to_sync(runner.snapshot_service.load_snapshot_payload)(str(snapshot.id)).config
    assert crawl.permissions == snapshot.permissions == "unlisted"
    assert runtime_config["ACTIVE_PERSONA"] == "Private"
    # Hooks receive a crawl-local copy. Check both its owner and the actual
    # contents so a fallback to Default cannot pass by using the right name.
    runtime_cookies = private_persona.local_runtime_root_for_crawl(crawl) / "cookies.txt"
    assert runtime_config["COOKIES_FILE"] == str(runtime_cookies)
    assert runtime_cookies.read_bytes() == private_cookies_file.read_bytes() == b"# Private cookies\n"
    assert not runtime_cookies.samefile(private_cookies_file)


@pytest.mark.django_db(transaction=True)
def test_add_view_selection_wins_over_persona_enable_default(public_add_enabled, live_server, browser_runtime, admin_user):
    from urllib.parse import urlsplit

    from playwright.sync_api import expect, sync_playwright

    port = urlsplit(live_server.url).port
    public_add_enabled.config["BASE_URL"] = f"http://archivebox.localhost:{port}"
    public_add_enabled.save(update_fields=["config"])
    Persona.objects.filter(name="Default").update(config={"PLUGINS": "title", "WGET_ENABLED": False, "WGET_TIMEOUT": 77})
    host = f"http://admin.archivebox.localhost:{port}"
    url = "https://news.ycombinator.com/"

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=[*browser_runtime["chrome_args"], "--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
        )
        page = browser.new_page()
        page.goto(f"{host}/admin/login/?next=/add/")
        page.locator('[name="username"]').fill(admin_user.username)
        page.locator('[name="password"]').fill("testpassword")
        page.get_by_role("button", name="Log in", exact=True).click()
        page.goto(f"{host}/add/")
        page.locator(".crawl-options > summary").filter(has_text="Crawl plugins").click()
        wget = page.get_by_role("switch", name="Enable wget from sidebar", exact=True)
        expect(wget).not_to_be_checked()
        page.locator('[data-preset="clear-all"]').click()
        wget.check()
        expect(wget).to_be_checked()
        prefilled = json.loads(page.locator('input[name="config"]').input_value())
        page.get_by_role("textbox", name="URLs:", exact=True).fill(url)
        with page.expect_response(
            lambda response: (
                response.request.is_navigation_request() and response.request.method == "POST" and response.url == f"{host}/add/"
            ),
        ) as submission:
            page.get_by_role("button", name="Save pages", exact=True).click()
        assert submission.value.status == 302
        browser.close()

    crawl = Crawl.objects.get(urls=url)
    assert "WGET_ENABLED" not in prefilled
    assert prefilled["WGET_TIMEOUT"] == 77
    assert crawl.config["PLUGINS"] == "wget"
    assert get_config(crawl=crawl)["WGET_ENABLED"] is True
    assert get_config(crawl=crawl)["WGET_TIMEOUT"] == 77


def test_add_view_applies_plugin_config_overrides(client, admin_user):
    client.force_login(admin_user)

    response = client.post(
        reverse("add"),
        data={
            **ADD_FORM_DEFAULTS,
            "url": "https://example.com/plugin-config",
            "url_filters_only_new": "1",
            "main_plugins": ["wget"],
            "plugin_config__wget__WGET_TIMEOUT": "77",
            "plugin_config__wget__WGET_WARC_ENABLED": "false",
            "plugin_config__chrome__CHROME_BINARY": "/tmp/malicious-chrome",
            "config": '{"NODE_BINARY": "/tmp/malicious-node", "OPENCODE_ENABLED": true, "opencode_port": 4600, "PLUGINS": "pdf"}',
        },
        HTTP_HOST=ADMIN_HOST,
    )

    assert response.status_code == 302

    crawl = Crawl.objects.order_by("-created_at").first()
    assert crawl is not None
    assert crawl.config["PLUGINS"] == "wget"
    assert get_config(crawl=crawl)["WGET_ENABLED"] is True
    assert crawl.config["WGET_TIMEOUT"] == 77
    assert crawl.config["WGET_WARC_ENABLED"] is False
    assert "WGET_ENABLED" not in crawl.config
    assert "CHROME_BINARY" not in crawl.config
    assert "NODE_BINARY" not in crawl.config
    assert not {"OPENCODE_ENABLED", "OPENCODE_PORT"}.intersection(key.upper() for key in crawl.config)


def test_add_view_rejects_explicitly_disabling_every_selected_plugin(client, admin_user):
    client.force_login(admin_user)
    url = "https://news.ycombinator.com/"
    response = client.post(
        reverse("add"),
        data={
            **ADD_FORM_DEFAULTS,
            "url": url,
            "main_plugins": ["wget"],
            "config": json.dumps({"WGET_ENABLED": False}),
        },
        HTTP_HOST=ADMIN_HOST,
    )
    assert response.status_code == 200
    form = response.context["form"]
    assert form.errors == {"config": ["Plugin overrides disabled every selected capture plugin."]}
    assert json.loads(form["config"].value()) == {"WGET_ENABLED": False}
    assert fromstring(response.content).xpath('//details[@open]//*[@id="id_config"]')
    assert not Crawl.objects.filter(urls=url).exists()


@pytest.mark.parametrize("empty_filters", [False, True])
def test_add_view_public_submission_ignores_plugin_and_custom_config(client, add_staff, admin_user, public_add_enabled, empty_filters):
    client.force_login(add_staff)
    public_add_enabled.config.update({"URL_ALLOWLIST": "example.com", "URL_DENYLIST": "example.com/global-blocked"})
    public_add_enabled.save(update_fields=["config"])

    response = client.post(
        reverse("add"),
        data={
            **ADD_FORM_DEFAULTS,
            "url": "https://example.com/public-safe",
            "max_urls": "10",
            "crawl_max_size": "45mb",
            "crawl_timeout": "120",
            "timeout": "1.5m",
            "snapshot_max_size": "5mb",
            "delete_after": "2h",
            "crawl_max_concurrent_snapshots": "2",
            "url_filters_allowlist": "" if empty_filters else "example.com",
            "url_filters_denylist": "" if empty_filters else "cdn.example.com",
            "url_filters_only_new": "1",
            "notes": "public add",
            "schedule": "daily",
            "start_paused": "on",
            "main_plugins": ["wget"],
            "plugin_config__twocaptcha__TWOCAPTCHA_API_KEY": "posted-token",
            "plugin_config__wget__WGET_TIMEOUT": "77",
            "config": '{"NODE_BINARY": "/tmp/node", "TWOCAPTCHA_API_KEY": "posted-token", "URL_ALLOWLIST": "bad.example.com"}',
        },
        HTTP_HOST=ADMIN_HOST,
    )

    assert response.status_code == 302, response.context["form"].errors if response.context else response.content.decode()
    crawl = Crawl.objects.order_by("-created_at").first()
    assert crawl is not None
    assert crawl.config["CRAWL_MAX_URLS"] == 10
    assert crawl.config["CRAWL_MAX_SIZE"] == 45 * 1024 * 1024
    assert crawl.config["CRAWL_TIMEOUT"] == 120
    assert crawl.config["TIMEOUT"] == 90
    assert crawl.config["SNAPSHOT_MAX_SIZE"] == 5 * 1024 * 1024
    assert crawl.config["DELETE_AFTER"] == "2h"
    assert crawl.config["CRAWL_MAX_CONCURRENT_SNAPSHOTS"] == 2
    assert crawl.config["URL_ALLOWLIST"] == "example.com"
    assert crawl.config["URL_DENYLIST"] == (
        "example.com/global-blocked\n" + default_url_exclusions() if empty_filters else "cdn.example.com"
    )
    assert not crawl.url_passes_filters("https://other.example/public-safe")
    assert not crawl.url_passes_filters("https://example.com/global-blocked" if empty_filters else "https://cdn.example.com/")
    assert crawl.config.get("PLUGINS", "") == ""
    assert crawl.config.get("WGET_TIMEOUT") != 77
    assert crawl.config.get("NODE_BINARY") != "/tmp/node"
    assert crawl.config.get("TWOCAPTCHA_API_KEY") != "posted-token"
    assert crawl.config.get("INDEX_ONLY") is not True
    assert crawl.status == Crawl.StatusChoices.QUEUED
    assert crawl.schedule is None

    if empty_filters:
        client.force_login(admin_user)
        response = client.post(
            reverse("add"),
            data={**ADD_FORM_DEFAULTS, "url": "https://other.example/admin-cleared", "crawl_max_concurrent_snapshots": "2"},
            HTTP_HOST=ADMIN_HOST,
        )
        assert response.status_code == 302, response.context["form"].errors if response.context else response.content.decode()
        cleared = Crawl.objects.order_by("-created_at").first()
        assert cleared is not None
        assert cleared.config["URL_ALLOWLIST"] == ""
        assert cleared.config["URL_DENYLIST"] == ""
        assert cleared.url_passes_filters("https://other.example/admin-cleared")


def test_add_view_creates_scheduled_crawl_in_inline_created_folder(client, admin_user):
    from archivebox.core.models import Folder

    client.force_login(admin_user)
    parent = Folder.objects.create(name="News")
    response = client.post(
        reverse("admin:core_folder_save"),
        {"name": "Daily", "parent": parent.pk},
        HTTP_HOST=ADMIN_HOST,
    )
    assert response.status_code == 200
    folder = Folder.objects.get(pk=response.json()["id"])
    response = client.get(reverse("add"), {"folder": folder.pk}, HTTP_HOST=ADMIN_HOST)
    assert response.status_code == 200
    assert response.context["form"]["folder"].value() == str(folder.pk)
    assert b"News / Daily" in response.content
    assert b'id="folder-dialog"' in response.content
    response = client.post(
        reverse("add"),
        {**ADD_FORM_DEFAULTS, "url": "https://news.ycombinator.com/newest", "folder": folder.pk, "schedule": "daily"},
        HTTP_HOST=ADMIN_HOST,
    )
    assert response.status_code == 302, response.context["form"].errors if response.context else response.content.decode()
    crawl = Crawl.objects.get(folder=folder)
    assert crawl.schedule.template_id == crawl.pk
    assert crawl.create_snapshots_from_urls()[0].folder_id == folder.pk
    recurring = crawl.schedule.enqueue()
    assert recurring.folder_id == folder.pk
    assert recurring.schedule_id == crawl.schedule_id


def test_add_view_rejects_missing_folder_before_creating_crawl(client, admin_user):
    client.force_login(admin_user)
    response = client.post(
        reverse("add"),
        {**ADD_FORM_DEFAULTS, "url": "https://example.com/missing-folder", "folder": 999999},
        HTTP_HOST=ADMIN_HOST,
    )
    assert response.status_code == 200
    assert "folder" in response.context["form"].errors
    assert not Crawl.objects.exists()


def test_public_add_does_not_offer_or_accept_private_folder_assignment(client, admin_user, public_add_enabled):
    from archivebox.core.models import Folder

    folder = Folder.objects.create(name="Private folder name", permissions="private")
    response = client.get(reverse("add"), HTTP_HOST=WEB_HOST)
    assert response.status_code == 302
    assert b'"id_folder"' not in response.content and folder.name.encode() not in response.content
    response = client.post(
        reverse("add"),
        {**ADD_FORM_DEFAULTS, "url": "https://example.com/public-folder", "folder": folder.pk},
        HTTP_HOST=WEB_HOST,
    )
    assert response.status_code == 302
    assert not Crawl.objects.exists()


def test_add_view_queues_crawl_for_background_runner(client, admin_user):
    client.force_login(admin_user)

    response = client.post(
        reverse("add"),
        data={
            **ADD_FORM_DEFAULTS,
            "url": "https://example.com",
            "url_filters_only_new": "1",
        },
        HTTP_HOST=ADMIN_HOST,
    )

    assert response.status_code == 302
    crawl = Crawl.objects.order_by("-created_at").first()
    assert crawl is not None
    assert crawl.status == Crawl.StatusChoices.QUEUED
    assert crawl.retry_at is not None
    assert crawl.urls == "https://example.com"
    assert crawl.snapshot_set.count() == 0


def test_add_view_start_paused_creates_paused_crawl_without_snapshots(client, admin_user):
    client.force_login(admin_user)

    response = client.post(
        reverse("add"),
        data={
            **ADD_FORM_DEFAULTS,
            "url": "https://example.com/paused",
            "depth": "1",
            "url_filters_only_new": "1",
            "start_paused": "on",
        },
        HTTP_HOST=ADMIN_HOST,
    )

    assert response.status_code == 302, response.context["form"].errors if response.context else response.content.decode()
    crawl = Crawl.objects.order_by("-created_at").first()
    assert crawl is not None
    assert crawl.status == Crawl.StatusChoices.PAUSED
    assert crawl.retry_at == RETRY_AT_MAX
    assert crawl.urls == "https://example.com/paused"
    assert crawl.snapshot_set.count() == 0
    assert crawl.config.get("INDEX_ONLY") is not True


def test_add_view_extracts_urls_from_mixed_text_input(client, admin_user):
    client.force_login(admin_user)

    response = client.post(
        reverse("add"),
        data={
            **ADD_FORM_DEFAULTS,
            "url": (
                "https://sweeting.me,https://google.com\n"
                "Notes: [ArchiveBox](https://github.com/ArchiveBox/ArchiveBox), https://news.ycombinator.com\n"
                "[Wiki](https://en.wikipedia.org/wiki/Classification_(machine_learning))\n"
                '{"items":["https://example.com/three"]}\n'
                "csv,https://example.com/four"
            ),
            "url_filters_only_new": "1",
        },
        HTTP_HOST=ADMIN_HOST,
    )

    assert response.status_code == 302

    crawl = Crawl.objects.order_by("-created_at").first()
    assert crawl is not None
    expected_input = (
        "https://sweeting.me,https://google.com\n"
        "Notes: [ArchiveBox](https://github.com/ArchiveBox/ArchiveBox), https://news.ycombinator.com\n"
        "[Wiki](https://en.wikipedia.org/wiki/Classification_(machine_learning))\n"
        '{"items":["https://example.com/three"]}\n'
        "csv,https://example.com/four"
    )
    assert crawl.urls == expected_input
    assert crawl.snapshot_set.count() == 0


def test_add_view_trims_trailing_punctuation_from_markdown_urls(client, admin_user):
    client.force_login(admin_user)

    response = client.post(
        reverse("add"),
        data={
            **ADD_FORM_DEFAULTS,
            "url": ("Docs: https://github.com/ArchiveBox/ArchiveBox.\nIssue: https://github.com/abc?abc#234234?."),
            "url_filters_only_new": "1",
        },
        HTTP_HOST=ADMIN_HOST,
    )

    assert response.status_code == 302

    crawl = Crawl.objects.order_by("-created_at").first()
    assert crawl is not None
    expected_input = "Docs: https://github.com/ArchiveBox/ArchiveBox.\nIssue: https://github.com/abc?abc#234234?."
    assert crawl.urls == expected_input
    assert crawl.snapshot_set.count() == 0


def test_add_view_exposes_api_token_for_tag_widget_autocomplete(client, admin_user):
    client.force_login(admin_user)

    response = client.get(reverse("add"), HTTP_HOST=ADMIN_HOST)

    assert response.status_code == 200
    assert b"window.ARCHIVEBOX_API_KEY" in response.content


def _create_tagged_snapshot(user, *, permissions="public"):
    crawl = Crawl.objects.create(urls="https://example.com", created_by=user, config={"PERMISSIONS": permissions})
    snapshot = Snapshot.from_json({"url": "https://example.com", "tags": "archive"}, overrides={"crawl": crawl})
    assert snapshot is not None
    return snapshot


def test_tags_autocomplete_requires_auth_when_public_index_disabled(client, admin_user):
    Machine.from_json({"config": {"PUBLIC_INDEX": False}})
    _create_tagged_snapshot(admin_user)

    response = client.get(
        reverse("api-1:tags_autocomplete"),
        {"q": "a"},
        HTTP_HOST=ADMIN_HOST,
    )

    assert response.status_code == 401


def test_tags_autocomplete_lists_only_public_snapshot_tags(client, admin_user):
    Machine.from_json({"config": {"PUBLIC_INDEX": True}})
    _create_tagged_snapshot(admin_user)
    _create_tagged_snapshot(admin_user, permissions="unlisted")
    Tag.objects.create(name="private-empty")

    response = client.get(
        reverse("api-1:tags_autocomplete"),
        {"q": "a"},
        HTTP_HOST=ADMIN_HOST,
    )

    assert response.status_code == 200
    assert response.json()["tags"][0]["name"] == "archive"


def test_tags_autocomplete_allows_authenticated_user_when_public_index_disabled(client, admin_user):
    Machine.from_json({"config": {"PUBLIC_INDEX": False}})
    Tag.objects.create(name="archive")
    client.force_login(admin_user)

    response = client.get(
        reverse("api-1:tags_autocomplete"),
        {"q": "a"},
        HTTP_HOST=ADMIN_HOST,
    )

    assert response.status_code == 200
    assert response.json()["tags"][0]["name"] == "archive"


@pytest.mark.parametrize("page", ["add", "persona_change"])
def test_plugin_grid_includes_settings_for_its_page_and_timestamps_last(admin_client, admin_user, page):
    from archivebox.plugins.discovery import get_plugin_catalog
    from archivebox.config.common import ArchiveBoxConfig, SYSTEM_PLUGIN_NAMES, config_field_metadata
    from archivebox.config import CONSTANTS_CONFIG

    if page == "add":
        url = reverse("add")
    else:
        persona = Persona.objects.create(name="PluginGridPersona", created_by=admin_user)
        url = reverse("admin:personas_persona_change", args=[persona.pk])
    response = admin_client.get(url, HTTP_HOST=ADMIN_HOST)
    assert response.status_code == 200
    form = response.context["form"] if page == "add" else response.context["adminform"].form
    names = [plugin["name"] for group in form.plugin_groups for plugin in group["plugins"]]
    expected = {plugin.name for plugin in get_plugin_catalog().values() if not plugin.config.hidden}
    expected -= SYSTEM_PLUGIN_NAMES
    assert set(names).isdisjoint(SYSTEM_PLUGIN_NAMES)
    assert "sentry" not in names
    importer_names = {plugin.name for plugin in get_plugin_catalog().values() if plugin.config.category == "importers"}
    if page == "add":
        expected -= importer_names
        assert not set(names) & importer_names
        assert b'data-plugin-name="importer_rss"' not in response.content
    else:
        assert importer_names <= set(names)
        assert set(names).isdisjoint(SYSTEM_PLUGIN_NAMES)
        derived = ArchiveBoxConfig.runtime_derived_config_keys() | set(ArchiveBoxConfig.computed_config_keys)
        expected |= {
            plugin.name
            for plugin in get_plugin_catalog().values()
            if plugin.config.hidden
            and plugin.name not in SYSTEM_PLUGIN_NAMES
            and any(
                key not in CONSTANTS_CONFIG
                and key not in derived
                and ArchiveBoxConfig.scope_for_key(key) in {"crawl_frozen", "crawl_execution"}
                for key in plugin.manifest.get("properties", {})
            )
        }
        expected -= SYSTEM_PLUGIN_NAMES
        expected.discard("base")
        expected.add("crawl_defaults")
        # The Persona form folds shared base settings into Crawl Defaults.
        # Read their scope from the manifest so new shared fields are checked too.
        expected_keys = {
            key
            for key, metadata in config_field_metadata(include_execution=True).items()
            if metadata["plugin"] in {"archivebox", "base"}
            and key != "PLUGINS"
            and key.isupper()
            and key not in CONSTANTS_CONFIG
            and key not in derived
            and key not in {"SECRET_KEY", "PERMISSIONS"}
            and metadata["scope"] in {"crawl_frozen", "crawl_execution"}
        }
        core_cards = [plugin for group in form.plugin_groups for plugin in group["plugins"] if plugin.get("is_core")]
        assert [plugin["name"] for plugin in core_cards] == ["crawl_defaults"]
        expected_keys.add("BANDWIDTH_PER_DOMAIN")
        assert {"COOKIES_FILE", "TIMEOUT", "MEMORY_LIMIT", "MEMORY_MIN_FREE", "USER_AGENT"} <= expected_keys
        assert {field["key"] for field in core_cards[0]["config_fields"]} == expected_keys
    assert set(names) == expected
    assert len(names) == len(expected)
    for name in expected:
        assert f'data-plugin-name="{name}"'.encode() in response.content
    # The same schema drives each visible card, including newly installed plugins.
    # Check every plugin's category and rendered controls, not a fixed allowlist.
    catalog = get_plugin_catalog()
    category_fields = {category: field for category, field, _title in form.plugin_group_specs}
    for group in form.plugin_groups:
        for card in group["plugins"]:
            if card.get("is_core"):
                assert group["field_name"] == "system"
            elif catalog[card["name"]].config.hidden:
                assert group["field_name"] == "shared_settings"
            else:
                assert group["field_name"] == category_fields.get(catalog[card["name"]].config.category, "other_plugins")
            for field in card["config_fields"]:
                assert f'name="{field["input_name"]}"'.encode() in response.content
    timestamp_field = category_fields[catalog["opentimestamps"].config.category]
    timestamp_group = next(group for group in form.plugin_groups if group["field_name"] == timestamp_field)
    assert timestamp_group["plugins"][-1]["name"] == "opentimestamps"
    document = fromstring(response.content)
    for name in ("autotag", "autosummary", "opentimestamps", "pdftoppm", "liteparse"):
        field = category_fields[catalog[name].config.category]
        tab = document.get_element_by_id(f"plugin-tab-{field}-{name}")
        assert tab.find_class("plugin-choice-name")[0].text_content() == catalog[name].manifest["title"]
        assert tab.get("aria-controls") == f"plugin-panel-{field}-{name}"
    assert b'name="plugin_config__opentimestamps__OPENTIMESTAMPS_TIMEOUT"' in response.content
    if page == "add":
        assert "opentimestamps" in dict(form.fields[timestamp_field].choices)
    else:
        assert b'name="plugin_config__opentimestamps__OPENTIMESTAMPS_ENABLED"' in response.content


@pytest.mark.parametrize("site", ["cross-site", "same-site", ""])
def test_web_add_external_link_uses_public_persona_even_when_signed_in(admin_user, site):
    reader = Persona.objects.create(name="Public Reader", config={"PERMISSIONS": "public", "TIMEOUT": 83})
    Machine.from_json({"config": {"PUBLIC_ADD_VIEW": True, "ANONYMOUS_PERSONA": reader.name}})
    client = Client(enforce_csrf_checks=True)
    client.force_login(admin_user)
    url = "https://news.ycombinator.com/newest?next=1&n=2"
    response = client.get(
        f"/web/{url}",
        HTTP_HOST=ADMIN_HOST,
        HTTP_SEC_FETCH_SITE=site,
        HTTP_SEC_FETCH_USER="?1",
        HTTP_SEC_FETCH_MODE="navigate",
        HTTP_SEC_FETCH_DEST="document",
    )
    assert response.status_code == 200
    assert not Snapshot.objects.exists() and not Crawl.objects.exists()
    form = fromstring(response.content).forms[0]
    response = client.post(form.action, {**dict(form.form_values()), "save_as": "anonymous"}, HTTP_HOST=ADMIN_HOST)
    assert response.status_code == 302
    snapshot = Snapshot.objects.get(url=url)
    assert snapshot.crawl.persona == reader
    assert snapshot.crawl.config["TIMEOUT"] == 83
    assert snapshot.permissions == "public"
    assert client.get(f"/web/{url}", HTTP_HOST=ADMIN_HOST)["Location"] == response["Location"]
    assert Crawl.objects.count() == Snapshot.objects.count() == 1


def test_web_add_requires_confirmation_without_public_add(admin_user):
    client = Client(enforce_csrf_checks=True)
    client.force_login(admin_user)
    url = "https://news.ycombinator.com/news?p=2&n=3"
    path = f"/web/{url}"
    for site in ("same-site", "cross-site", "same-origin", "none", ""):
        response = client.get(path, HTTP_HOST=ADMIN_HOST, HTTP_SEC_FETCH_SITE=site)
        assert response.status_code == 200
        assert fromstring(response.content).forms[0].fields["savepagenow"] == url
        assert b"requestSubmit" not in response.content
        assert b"autofocus" in response.content
    assert client.post(path, HTTP_HOST=ADMIN_HOST).status_code == 403
    assert not Crawl.objects.exists()
    assert not Snapshot.objects.exists()


@pytest.mark.parametrize("name", ["Missing", "Private"])
def test_web_add_does_not_fall_back_to_another_public_persona(client, name, add_staff):
    client.force_login(add_staff)
    Persona.objects.create(name="Private", config={"PERMISSIONS": "private"})
    Machine.from_json({"config": {"PUBLIC_ADD_VIEW": True, "ANONYMOUS_PERSONA": name}})
    response = client.post(
        "/add/",
        {"savepagenow": "https://www.djangoproject.com/", "save_as": "anonymous", "confirmed": "1"},
        HTTP_HOST=ADMIN_HOST,
    )
    assert response.status_code == 403
    assert not Crawl.objects.exists()
    assert not Snapshot.objects.exists()


@pytest.mark.parametrize("site", ["none", "same-origin"])
def test_web_add_auto_submit_uses_anonymous_despite_private_preference(admin_user, site):
    from urllib.parse import quote

    chosen = Persona.objects.create(name="My Private", config={"PERMISSIONS": "private", "TIMEOUT": 87})
    Machine.from_json({"config": {"PUBLIC_ADD_VIEW": True, "DEFAULT_PERSONA": chosen.name if site == "none" else "Default"}})
    client = Client(enforce_csrf_checks=True)
    client.force_login(admin_user)
    if site == "same-origin":
        client.cookies["archivebox_add_persona"] = quote(chosen.name)
    url = "https://news.ycombinator.com/news?p=2&persona=Anonymous"
    page = client.get(
        f"/web/{url}",
        HTTP_HOST=ADMIN_HOST,
        HTTP_SEC_FETCH_SITE=site,
        HTTP_SEC_FETCH_USER="?1",
        HTTP_SEC_FETCH_MODE="navigate",
        HTTP_SEC_FETCH_DEST="document",
    )
    assert page.status_code == 200
    assert "no-store" in page["Cache-Control"]
    assert b"requestSubmit" in page.content
    form = fromstring(page.content).forms[0]
    assert form.fields["savepagenow"] == url
    assert form.fields["save_as"] == "anonymous"
    for invalid in ("default", "preferred", ""):
        assert client.post(form.action, {**dict(form.form_values()), "save_as": invalid}, HTTP_HOST=ADMIN_HOST).status_code == 403
    assert client.post(form.action, {"savepagenow": url}, HTTP_HOST=ADMIN_HOST).status_code == 403
    assert not Crawl.objects.exists() and not Snapshot.objects.exists()
    response = client.post(form.action, dict(form.form_values()), HTTP_HOST=ADMIN_HOST)
    assert response.status_code == 302
    snapshot = Snapshot.objects.get(url=url)
    assert snapshot.crawl.persona.name == "Anonymous"
    assert snapshot.crawl.created_by == admin_user
    assert snapshot.crawl.config["TIMEOUT"] != 87
    assert snapshot.permissions == "public"
    assert client.post(form.action, dict(form.form_values()), HTTP_HOST=ADMIN_HOST)["Location"] == response["Location"]
    assert Crawl.objects.count() == Snapshot.objects.count() == 1


def test_web_add_uses_synced_anonymous_persona(client, api_headers, public_add_enabled, add_staff):
    from archivebox.tests.conftest import api_client_request

    anonymous = Persona.objects.get(name="Anonymous")
    cookies = "# Netscape HTTP Cookie File\nnews.ycombinator.com\tFALSE\t/\tTRUE\t0\tshowdead\tyes\n"
    synced = api_client_request(
        client,
        "post",
        "/api/v1/personas/sync",
        payload={
            "extension_persona_id": "extension-anonymous",
            "name": anonymous.name,
            "settings": {"language": "en-US"},
            "cookies_txt": cookies,
        },
        headers=api_headers,
    )
    assert synced.status_code == 200, synced.content
    assert synced.json()["created"] is False
    assert synced.json()["persona"]["id"] == str(anonymous.pk)
    url = "https://news.ycombinator.com/newest"
    visitor = Client(enforce_csrf_checks=True)
    assert visitor.head(f"/web/{url}", HTTP_HOST=WEB_HOST).status_code == 302
    assert not Crawl.objects.exists() and not Snapshot.objects.exists()
    assert visitor.get(f"/web/{url}", HTTP_HOST=WEB_HOST).status_code == 302
    assert not Crawl.objects.exists() and not Snapshot.objects.exists()
    visitor.force_login(add_staff)
    form = fromstring(visitor.get(f"/web/{url}", HTTP_HOST=ADMIN_HOST).content).forms[0]
    assert visitor.post(form.action, {**dict(form.form_values()), "save_as": "anonymous"}, HTTP_HOST=ADMIN_HOST).status_code == 302
    snapshot = Snapshot.objects.get(url=url)
    assert snapshot.crawl.persona == anonymous
    assert snapshot.permissions == "public"
    config = get_config(crawl=snapshot.crawl)
    assert config["BROWSER_LANGUAGE"] == "en-US"
    assert config.COOKIES_FILE == anonymous.path / "cookies.txt"
    assert require(config.COOKIES_FILE).read_text() == cookies


@pytest.mark.parametrize("host", ["192.168.1.25", "[::1]", "localhost", "unresolved.invalid"])
@pytest.mark.parametrize("choice", ["default", "anonymous"])
def test_web_add_nonpublic_needs_login_and_explicit_confirmation(admin_user, public_add_enabled, host, choice):
    from urllib.parse import parse_qs, quote, urlsplit

    client = Client(enforce_csrf_checks=True)
    url = f"http://{host}/notes?x=1&y=2"
    path = f"/web/{url}"
    response = client.get(path, HTTP_HOST=WEB_HOST, HTTP_SEC_FETCH_SITE="cross-site")
    assert response.status_code == 302
    encoded_path = quote(path, safe="/:?=&")
    assert response["Location"] == f"http://{ADMIN_HOST}{encoded_path}"
    guest = client.get(encoded_path, HTTP_HOST=ADMIN_HOST)
    assert guest.status_code == 200
    assert b"may be on a private network" in guest.content
    assert b"Log in and archive as Anonymous" in guest.content
    assert b"make public" not in guest.content
    guest_form = fromstring(guest.content).forms[0]
    assert guest_form.xpath(".//button/@value") == ["anonymous", "default"]
    assert guest_form.xpath(".//button[@autofocus]/@value") == ["anonymous"]
    assert client.post(encoded_path, {"save_as": choice}, HTTP_HOST=ADMIN_HOST).status_code == 403
    login = client.post(encoded_path, {**dict(guest_form.form_values()), "save_as": choice}, HTTP_HOST=ADMIN_HOST)
    assert login.status_code == 302
    location = urlsplit(login["Location"])
    assert location.path == "/admin/login/"
    assert parse_qs(location.query) == {"next": [encoded_path]}

    assert not Crawl.objects.exists() and not Snapshot.objects.exists()
    client.force_login(admin_user)
    for site in ("cross-site", "none", "same-origin"):
        page = client.get(
            path,
            HTTP_HOST=ADMIN_HOST,
            HTTP_SEC_FETCH_SITE=site,
            HTTP_SEC_FETCH_MODE="navigate",
            HTTP_SEC_FETCH_DEST="document",
            HTTP_SEC_FETCH_USER="?1",
        )
        assert page.status_code == 200
        assert b"requestSubmit" not in page.content
        assert "no-store" in page["Cache-Control"]
        form = fromstring(page.content).forms[0]
        assert form.fields["savepagenow"] == url
        assert form.xpath(".//button[@autofocus]/@value") == ["anonymous"]
        assert url in form.text_content()
        assert b"Archive as Anonymous" in page.content
        assert b"make public" not in page.content
        assert form.xpath(".//button/@value") == ["anonymous", "default"]
        assert form.xpath(".//button[kbd]/@value") == ["anonymous"]
        assert b"Archive with your Default Persona" in page.content
        choose = urlsplit(form.xpath(".//a/@href")[0])
        assert choose.path == "/add/" and parse_qs(choose.query) == {"url": [url]}
    auto = {"savepagenow": url, "csrfmiddlewaretoken": form.fields["csrfmiddlewaretoken"], "save_as": "anonymous"}
    assert client.post(form.action, auto, HTTP_HOST=ADMIN_HOST).status_code == 403
    assert client.post(form.action, {"savepagenow": url, "save_as": choice}, HTTP_HOST=ADMIN_HOST).status_code == 403
    assert not Crawl.objects.exists() and not Snapshot.objects.exists()
    result = client.post(form.action, {**dict(form.form_values()), "save_as": choice}, HTTP_HOST=ADMIN_HOST)
    assert result.status_code == 302
    snapshot = Snapshot.objects.get(url=url)
    assert snapshot.crawl.persona.name == choice.title()
    assert snapshot.crawl.persona.permissions == "public"
    assert snapshot.crawl.permissions == snapshot.permissions == "private"
    assert Client().get(path, HTTP_HOST=ADMIN_HOST).status_code == 200
    denied = Client().get(urlsplit(result["Location"]).path, HTTP_HOST=WEB_HOST)
    assert denied.status_code == 302
    assert "/admin/core/snapshot/auth/" in denied["Location"] or "/admin/login/" in denied["Location"]
    assert snapshot.crawl.created_by == admin_user
    assert client.get(path, HTTP_HOST=ADMIN_HOST)["Location"] == result["Location"]
    assert Crawl.objects.count() == Snapshot.objects.count() == 1


@pytest.mark.parametrize("choice", ["default", "anonymous"])
def test_web_public_choice_after_login(admin_user, choice):
    from urllib.parse import urlsplit, parse_qs

    client = Client(enforce_csrf_checks=True)
    url = "https://www.djangoproject.com/start/?x=1&y=2"
    path = "/web/" + url
    page = client.get(path, HTTP_HOST=ADMIN_HOST, HTTP_SEC_FETCH_SITE="cross-site")
    assert page.status_code == 200
    form = fromstring(page.content).forms[0]
    assert form.xpath('.//button[@value="anonymous"]')
    assert b"and make public" in page.content
    assert form.xpath('.//button[@value="default"]')
    login = client.post(path, {**dict(form.form_values()), "save_as": choice}, HTTP_HOST=ADMIN_HOST)
    assert login.status_code == 302
    assert parse_qs(urlsplit(login["Location"]).query) == {"next": [path]}
    client.force_login(admin_user)
    page = client.get(
        path,
        HTTP_HOST=ADMIN_HOST,
        HTTP_SEC_FETCH_SITE="same-origin",
        HTTP_SEC_FETCH_MODE="navigate",
        HTTP_SEC_FETCH_DEST="document",
        HTTP_SEC_FETCH_USER="?1",
    )
    assert page.status_code == 200
    assert (b"requestSubmit" in page.content) == (choice == "anonymous")
    assert not Crawl.objects.exists()
    form = fromstring(page.content).forms[0]
    if choice == "default":
        assert form.xpath('.//button[@value="anonymous"]')
        client.cookies["archivebox_add_persona"] = "Anonymous"
        assert form.xpath(".//button[@autofocus]/@value") == ["anonymous"]
        assert client.post(form.action, dict(form.form_values()), HTTP_HOST=ADMIN_HOST).status_code == 403
    response = client.post(form.action, {**dict(form.form_values()), "save_as": choice}, HTTP_HOST=ADMIN_HOST)
    assert response.status_code == 302
    snapshot = Snapshot.objects.get(url=url)
    assert snapshot.crawl.persona.name == choice.title()
    if choice == "anonymous":
        assert snapshot.permissions == "public"


def test_web_add_signed_in_external_click_without_public_add(admin_user):
    client = Client(enforce_csrf_checks=True)
    client.force_login(admin_user)
    url = "https://www.djangoproject.com/start/"
    response = client.get(
        "/web/" + url,
        HTTP_HOST=ADMIN_HOST,
        HTTP_SEC_FETCH_SITE="cross-site",
        HTTP_SEC_FETCH_MODE="navigate",
        HTTP_SEC_FETCH_DEST="document",
        HTTP_SEC_FETCH_USER="?1",
    )
    assert response.status_code == 200
    assert not Snapshot.objects.exists() and not Crawl.objects.exists()
    form = fromstring(response.content).forms[0]
    response = client.post(form.action, {**dict(form.form_values()), "save_as": "anonymous"}, HTTP_HOST=ADMIN_HOST)
    assert response.status_code == 302
    snapshot = Snapshot.objects.get(url=url)
    assert snapshot.crawl.persona.name == "Anonymous"
    assert snapshot.permissions == "public"
    assert snapshot.crawl.created_by == admin_user


def test_crawl_affinity(client, admin_user, initialized_persona, add_staff):
    from archivebox.crawls.base_algorithm import preferred_crawl_id
    from archivebox.workers.runner import run_due_crawl, run_due_snapshot
    from archivebox.crawls.base_algorithm import queue_policy
    from archivebox.machine.models import NetworkInterface

    client.force_login(admin_user)
    machine = Machine.current()
    iface = NetworkInterface.current(refresh=True)
    host = machine.hostname
    other = f'~hostname:"{host}"'
    initialized_persona.config = {"CRAWL_AFFINITY": other}
    initialized_persona.save()
    page = client.get(reverse("add"), HTTP_HOST=ADMIN_HOST)
    field = fromstring(page.content).xpath('//div[@id="crawl-affinity"]//input[@name="crawl_affinity"]')
    assert field[0].get("value") == other
    operators = json.loads(field[0].getparent().get("data-operators"))
    assert {"hostname", "os_arch", "iface__ip_public", "iface__ip_local"} <= {item["key"] for item in operators}
    lookups = json.loads(field[0].getparent().get("data-lookups"))
    assert any("iface__ip_public" in fields and "startswith" in ops for fields, ops in lookups["fields"])
    for invalid in ("hostname__exact=local", "os_arch__bad:1", "iface__bad:1", "num_uses_failed__range:0"):
        assert client.get(reverse("add"), {"preview_affinity": invalid}, HTTP_HOST=ADMIN_HOST).status_code == 400
    preview = client.get(reverse("add"), {"preview_affinity": other}, HTTP_HOST=ADMIN_HOST)
    assert preview.json() == {"matches": []}
    data = {**ADD_FORM_DEFAULTS, "url": "https://news.ycombinator.com/"}
    assert client.post(reverse("add"), data=data, HTTP_HOST=ADMIN_HOST).status_code == 302
    pinned = Crawl.objects.get()
    assert pinned.config["CRAWL_AFFINITY"] == other
    assert queue_policy().select(Crawl.objects.all()) is None
    assert not run_due_crawl(pinned, lock_seconds=10)
    child = Snapshot.from_json({"url": pinned.urls}, overrides={"crawl": pinned})
    assert child and child.retry_at
    assert not run_due_snapshot(child, lock_seconds=10)
    assert Snapshot.objects.get(pk=child.pk).retry_at == child.retry_at

    data.update(
        url="https://archivebox.io/",
        crawl_affinity=f'{other} OR (os_arch__iexact:"{machine.os_arch}" AND iface__ip_local:"{iface.ip_local}" '
        f'AND iface__ip_public__startswith:"{iface.ip_public[:2]}" AND iface__ip_public__contains:"{iface.ip_public[-2:]}")',
    )
    assert client.post(reverse("add"), data=data, HTTP_HOST=ADMIN_HOST).status_code == 302
    local = Crawl.objects.get(urls=data["url"])
    assert local.config["CRAWL_AFFINITY"] == data["crawl_affinity"]
    assert queue_policy().select(Crawl.objects.all()) == local.pk
    assert preferred_crawl_id(queue_policy().active(), spare=True) == local.pk
    assert queue_policy().select(pinned.snapshot_set.all()) is None
    # Change the saved expression after submission. A previous match must not survive a new claim.
    local.config["CRAWL_AFFINITY"] = f'~iface__machine__os_family:"{machine.os_family}"'
    local.save(update_fields=["config"])
    assert queue_policy().select(Crawl.objects.all()) is None
    local.config["CRAWL_AFFINITY"] = f'iface__ip_public__exact:"{iface.ip_public}" AND num_uses_failed__gte:0'
    local.save(update_fields=["config"])
    queued = Snapshot.from_json({"url": local.urls}, overrides={"crawl": local})
    assert queued and queue_policy().select(queue_policy().active()) == queued.pk

    data["crawl_affinity"] = "hostname:"
    invalid = client.post(reverse("add"), data=data, HTTP_HOST=ADMIN_HOST)
    assert invalid.status_code == 200 and invalid.context["form"].errors["crawl_affinity"]
    assert Crawl.objects.count() == 2

    data.update(url="https://github.com/ArchiveBox/ArchiveBox", crawl_affinity="")
    assert client.post(reverse("add"), data=data, HTTP_HOST=ADMIN_HOST).status_code == 302
    assert Crawl.objects.get(urls=data["url"]).config["CRAWL_AFFINITY"] == ""

    client.force_login(add_staff)
    page = client.get(reverse("add"), HTTP_HOST=ADMIN_HOST)
    assert fromstring(page.content).xpath('//div[@id="crawl-affinity"]//input/@value') == [other]
    assert b"django_abx_search/field.js" in page.content and b"django_abx_search/field.css" in page.content
    selected = client.get(reverse("add"), {"persona_config": initialized_persona.name}, HTTP_HOST=ADMIN_HOST)
    assert selected.json()["effective_config"]["CRAWL_AFFINITY"] == other
    pin = f'os_arch__iexact:"{machine.os_arch}"'
    assert client.get(reverse("add"), {"preview_affinity": pin}, HTTP_HOST=ADMIN_HOST).status_code == 200
    assert client.get(reverse("add"), {"crawl_affinity": pin}, HTTP_HOST=ADMIN_HOST).context["form"]["crawl_affinity"].value() == pin
    for restricted in ("config__isnull:true", "iface__machine__config__isnull:true", "process_set__isnull:true"):
        assert client.get(reverse("add"), {"preview_affinity": restricted}, HTTP_HOST=ADMIN_HOST).status_code == 400
        rejected = client.post(reverse("add"), data={**data, "crawl_affinity": restricted}, HTTP_HOST=ADMIN_HOST)
        assert rejected.status_code == 200 and rejected.context["form"].errors["crawl_affinity"]
    data.update(url="https://docs.archivebox.io/", crawl_affinity=pin)
    assert client.post(reverse("add"), data=data, HTTP_HOST=ADMIN_HOST).status_code == 302
    assert Crawl.objects.get(urls=data["url"]).config["CRAWL_AFFINITY"] == pin
    data.update(url="https://www.djangoproject.com/", crawl_affinity="")
    assert client.post(reverse("add"), data=data, HTTP_HOST=ADMIN_HOST).status_code == 302
    assert Crawl.objects.get(urls=data["url"]).config["CRAWL_AFFINITY"] == ""

    add_staff.user_permissions.clear()
    assert client.get(reverse("add"), {"preview_affinity": ""}, HTTP_HOST=ADMIN_HOST).status_code == 403
