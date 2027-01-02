from archivebox.tests import user_manager
from inspect import unwrap
import pytest
from django.contrib.auth import get_user_model
from django.test import RequestFactory

from archivebox.config import views as config_views
from django_abx_plugins import views as plugin_views
from archivebox.plugins.discovery import get_plugin_catalog
from archivebox.core import views as core_views
from archivebox.config import CONSTANTS
from archivebox.config.common import get_config_with_sources
from archivebox.machine.models import Machine
from archivebox.tests.conftest import ADMIN_TEST_HOST, install_real_binary


pytestmark = pytest.mark.django_db
User = get_user_model()


@pytest.fixture
def admin_user():
    return user_manager().create_superuser(
        username="configviewadmin",
        email="configviewadmin@test.com",
        password="testpassword",
    )


@pytest.fixture
def admin_request(admin_user):
    def request_for(path: str):
        request = RequestFactory().get(path)
        request.user = admin_user
        return request

    return request_for


@pytest.fixture
def machine():
    return Machine.current()


def test_environment_admin_is_superuser_only(client, admin_user):
    from django.contrib.auth.models import Permission
    from django.urls import reverse

    staff = user_manager().create_user(username="library-staff", password="library-login", is_staff=True)
    staff.user_permissions.add(Permission.objects.get(content_type__app_label="core", codename="view_snapshot"))
    staff.user_permissions.add(Permission.objects.get(content_type__app_label="crawls", codename="view_crawl"))
    assert client.login(username=staff.username, password="library-login")
    root = reverse("admin:admin-data-index-view")
    index = client.get("/admin/", HTTP_HOST=ADMIN_TEST_HOST)
    assert index.status_code == 200
    assert b"/admin/core/snapshot/" in index.content
    assert b"/admin/crawls/crawl/" in index.content
    add = f'abx-admin-action--add" href="{reverse("add")}"'.encode()
    assert add not in index.content
    assert root.encode() not in index.content
    for section in ("environment", "machine", "advanced"):
        assert f'id="abx-admin-{section}-title"'.encode() not in index.content
    for route in ("", "config/", "config/PUBLIC_INDEX/", "binaries/", "plugins/", "workers/", "logs/"):
        response = client.get(root + route, HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 403, route
    staff.user_permissions.add(Permission.objects.get(content_type__app_label="crawls", codename="add_crawl"))
    assert add in client.get("/admin/", HTTP_HOST=ADMIN_TEST_HOST).content
    assert client.login(username=admin_user.username, password="testpassword")
    assert root.encode() in client.get("/admin/", HTTP_HOST=ADMIN_TEST_HOST).content
    assert client.get(root, HTTP_HOST=ADMIN_TEST_HOST).status_code == 200
    assert client.get(root + "config/", HTTP_HOST=ADMIN_TEST_HOST).status_code == 200


@pytest.mark.django_db(transaction=True)
def test_get_db_binaries_by_name_collapses_youtube_dl_aliases(machine):
    install_real_binary(
        "youtube-dl",
        machine=machine,
        binproviders="env,uv,brew",
        overrides={"uv": {"install_args": ["youtube_dl"]}},
    )
    ytdlp = install_real_binary(
        "yt-dlp",
        machine=machine,
        binproviders="env,uv,brew",
        overrides={"uv": {"install_args": ["yt-dlp[default]"]}},
    )

    binaries = config_views.get_db_binaries_by_name()

    assert "yt-dlp" in binaries
    assert "youtube-dl" not in binaries
    assert binaries["yt-dlp"].id == ytdlp.id
    assert binaries["yt-dlp"].version == ytdlp.version
    assert binaries["yt-dlp"].abspath == ytdlp.abspath


@pytest.mark.django_db(transaction=True)
def test_binaries_list_view_uses_db_version_and_hides_youtube_dl_alias(admin_request, machine):
    binary = install_real_binary(
        "youtube-dl",
        machine=machine,
        binproviders="env,uv,brew",
        overrides={"uv": {"install_args": ["youtube_dl"]}},
    )

    context = unwrap(config_views.binaries_list_view)(admin_request("/admin/environment/binaries/"))

    assert len(context["table"]["Binary Name"]) == 1
    assert str(context["table"]["Binary Name"][0].link_item) == "yt-dlp"
    assert context["table"]["Recorded Version"][0] == binary.version
    assert context["table"]["Provided By"][0] == binary.binprovider
    assert context["table"]["Recorded Abspath"][0] == binary.abspath


def test_binaries_list_view_only_shows_persisted_records(admin_request):
    context = unwrap(config_views.binaries_list_view)(admin_request("/admin/environment/binaries/"))

    assert context["table"]["Binary Name"] == []
    assert context["table"]["Recorded Version"] == []
    assert context["table"]["Provided By"] == []
    assert context["table"]["Recorded Abspath"] == []


@pytest.mark.django_db(transaction=True)
def test_binaries_page_labels_removed_installation_as_recorded_metadata(admin_client, machine, hermetic_lib_dir):
    from pathlib import Path

    # Remove a real provider-owned installation, not the host Node launcher
    # now recorded after stripping abxpkg's env/bin projection.
    binary = install_real_binary("node", machine=machine, binproviders="node")
    binary_path = Path(binary.abspath)
    assert binary_path.is_relative_to(hermetic_lib_dir)
    assert binary_path.is_file()
    binary_path.unlink()
    assert not binary_path.exists()

    response = admin_client.get("/admin/environment/binaries/", HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    html = response.content.decode()
    assert "/admin/environment/binaries/node/" in html
    assert "Recorded Version" in html
    assert "Recorded Abspath" in html
    assert binary.version in html
    assert str(binary_path) in html
    assert f"✅ {binary.version}" not in html
    binary.refresh_from_db()
    assert binary.abspath == str(binary_path)


def test_dependencies_omit_inferred_process_backfills_without_deleting_provenance(admin_client, machine):
    from pathlib import Path

    from archivebox.machine.models import Binary, Process

    filenames = ["archive/cached-page/responses/index.html", "responses/vendor.chunk.js"]
    # Represent a database already upgraded by the original repair.
    inferred = [
        Binary.objects.create(
            machine=machine,
            name=Path(path).name,
            abspath=path,
            binproviders="env",
            binprovider="env",
            status=Binary.StatusChoices.INSTALLED,
            retry_at=None,
        )
        for path in filenames
    ]
    processes = [
        Process.objects.create(
            machine=machine,
            binary=binary,
            cmd=[path],
            process_type=Process.TypeChoices.HOOK,
            status=Process.StatusChoices.EXITED,
        )
        for binary, path in zip(inferred, filenames, strict=True)
    ]
    manual = Binary.from_json(
        {"name": "manual-tool", "abspath": "/opt/bin/manual-tool", "binproviders": "env", "binprovider": "env"},
    )
    Binary.objects.create(
        machine=machine,
        name="node",
        abspath="/usr/local/bin/node",
        version="",
        sha256="a" * 64,
        binproviders="env",
        binprovider="env",
        status=Binary.StatusChoices.INSTALLED,
        retry_at=None,
    )
    Binary.objects.create(
        machine=machine,
        name="ublock",
        abspath="/data/lib/chromewebstore/packages/ublock/manifest.json",
        version="1.2.3",
        binproviders="chromewebstore",
        binprovider="chromewebstore",
        status=Binary.StatusChoices.INSTALLED,
        retry_at=None,
    )

    result = admin_client.get("/admin/environment/binaries/", HTTP_HOST=ADMIN_TEST_HOST)
    assert result.status_code == 200
    assert "/admin/environment/binaries/node/" in result.text
    assert "/admin/environment/binaries/ublock/" in result.text
    assert "/admin/environment/binaries/manual-tool/" in result.text
    assert "manifest.json" in result.text
    assert all(path not in result.text for path in filenames)
    assert "vendor.chunk.js" not in result.text

    detail = admin_client.get("/admin/environment/binaries/vendor.chunk.js/", HTTP_HOST=ADMIN_TEST_HOST)
    assert detail.status_code == 200
    assert "No persisted Binary record found" in detail.text
    assert Binary.objects.filter(pk__in=[binary.pk for binary in inferred]).count() == len(inferred)
    assert list(
        Process.objects.filter(pk__in=[process.pk for process in processes]).order_by("pk").values_list("binary_id", flat=True),
    ) == [binary.pk for binary in inferred]
    assert manual and manual.version == manual.sha256 == "" and not manual.process_set.exists()


@pytest.mark.django_db(transaction=True)
def test_binary_detail_view_uses_canonical_db_record(admin_request, machine):
    db_binary = install_real_binary(
        "yt-dlp",
        machine=machine,
        binproviders="env,uv,brew",
        overrides={"uv": {"install_args": ["yt-dlp[default]"]}},
    )

    context = unwrap(config_views.binary_detail_view)(admin_request("/admin/environment/binaries/youtube-dl/"), key="youtube-dl")
    section = context["data"][0]

    assert context["title"] == "yt-dlp"
    assert section["fields"]["name"] == "yt-dlp"
    assert section["fields"]["version"] == db_binary.version
    assert section["fields"]["binprovider"] == db_binary.binprovider
    assert section["fields"]["abspath"] == db_binary.abspath
    assert f"/admin/machine/binary/{db_binary.id}/change/?_changelist_filters=q%3Dyt-dlp" in section["description"]


def test_binary_detail_view_marks_unrecorded_binary(admin_request):
    context = unwrap(config_views.binary_detail_view)(admin_request("/admin/environment/binaries/wget/"), key="wget")
    section = context["data"][0]

    assert section["description"] == "No persisted Binary record found"
    assert section["fields"]["status"] == "unrecorded"
    assert section["fields"]["binprovider"] == "not recorded"


def test_plugin_detail_view_renders_shipped_plugin_config_in_dedicated_sections(admin_request, machine):
    context = unwrap(plugin_views.plugin_detail_view)(admin_request("/admin/environment/plugins/builtin.wget/"), key="builtin.wget")

    config = get_plugin_catalog()["wget"].config
    assert context["title"] == config.title
    assert len(context["data"]) == 5

    summary_section, hooks_section, metadata_section, config_section, properties_section = context["data"]

    assert summary_section["fields"] == {
        "id": "builtin.wget",
        "name": "wget",
        "source": "builtin",
    }
    assert "abx_plugins/plugins/wget" in summary_section["description"]
    assert "https://plugins.archivebox.io/#wget" in summary_section["description"]

    assert hooks_section["name"] == "Hooks"
    assert hooks_section["fields"] == {}
    assert "on_Snapshot__35_wget.finite.bg.py" in hooks_section["description"]

    assert metadata_section["name"] == "Plugin Metadata"
    assert metadata_section["fields"] == {}
    # Descriptions are published independently with the plugin, just like titles.
    assert config.description.strip() and config.description in metadata_section["description"]
    assert "WGET_BINARY" in metadata_section["description"]
    assert "text/html" in metadata_section["description"]
    assert "application/warc" in metadata_section["description"]

    assert config_section["name"] == "config.json"
    assert config_section["fields"] == {}
    assert "<pre style=" in config_section["description"]
    assert "WGET_ENABLED" in config_section["description"]
    assert '<span style="color: light-dark(#0550ae, var(--blue));">"properties"</span>' in config_section["description"]

    assert properties_section["name"] == "Config Properties"
    assert properties_section["fields"] == {}
    assert f"/admin/machine/machine/{machine.id}/change/" in properties_section["description"]
    assert "/admin/machine/binary/" in properties_section["description"]
    assert "/admin/environment/binaries/" in properties_section["description"]
    assert "WGET_ENABLED" in properties_section["description"]
    assert "boolean" in properties_section["description"]
    assert "Enable wget archiving" in properties_section["description"]
    assert "/admin/environment/config/WGET_ENABLED/" in properties_section["description"]
    assert "/admin/environment/config/CHECK_SSL_VALIDITY/" in properties_section["description"]
    assert "/admin/environment/config/SAVE_WGET/" in properties_section["description"]
    assert "/admin/environment/binaries/wget/" in properties_section["description"]
    assert "WGET_BINARY" in properties_section["description"]


def test_get_config_definition_link_keeps_core_config_search_link():
    url, label = core_views.get_config_definition_link("CHECK_SSL_VALIDITY")

    assert "github.com/search" in url
    assert "CHECK_SSL_VALIDITY" in url
    assert label == "archivebox/config"


def test_get_config_definition_link_uses_plugin_config_json_for_plugin_options():
    url, label = core_views.get_config_definition_link("PARSE_DOM_OUTLINKS_ENABLED")

    assert url == "https://github.com/ArchiveBox/abx-plugins/tree/main/abx_plugins/plugins/parse_dom_outlinks/config.json"
    assert label == "abx_plugins/plugins/parse_dom_outlinks/config.json"


def test_live_config_value_view_renames_source_field_and_uses_plugin_definition_link(admin_request):
    context = unwrap(core_views.live_config_value_view)(
        admin_request("/admin/environment/config/PARSE_DOM_OUTLINKS_ENABLED/"),
        key="PARSE_DOM_OUTLINKS_ENABLED",
    )
    section = context["data"][0]

    assert "Currently read from" in section["fields"]
    assert "Source" not in section["fields"]
    assert section["fields"]["Currently read from"] == "Plugin Default"
    assert "abx_plugins/plugins/parse_dom_outlinks/config.json" in section["help_texts"]["Type"]


def test_live_config_list_view_escapes_machine_config_values(admin_request, machine):
    payload = '</code><script id="config-list-xss">window.__archivebox_config_list_xss__=1</script>'
    machine.config = {"USER_AGENT": payload}
    machine.save(update_fields=["config"])

    context = unwrap(core_views.live_config_list_view)(admin_request("/admin/environment/config/"))

    keys = [str(item.link_item) for item in context["table"]["Key"]]
    value_cell = str(context["table"]["Value"][keys.index("USER_AGENT")])
    assert '<script id="config-list-xss">' not in value_cell
    assert "&lt;/code&gt;&lt;script id=&quot;config-list-xss&quot;&gt;" in value_cell


def test_live_config_value_view_escapes_machine_config_source_values(admin_request, machine):
    payload = '</code><script id="config-value-xss">window.__archivebox_config_value_xss__=1</script>'
    machine.config = {"USER_AGENT": payload}
    machine.save(update_fields=["config"])

    context = unwrap(core_views.live_config_value_view)(
        admin_request("/admin/environment/config/USER_AGENT/"),
        key="USER_AGENT",
    )
    section = context["data"][0]

    assert section["fields"]["Currently read from"] == "Machine"
    assert section["fields"]["Value"] == payload
    help_text = str(section["help_texts"]["Value"])
    assert '<script id="config-value-xss">' not in help_text
    assert "&lt;/code&gt;&lt;script id=&quot;config-value-xss&quot;&gt;" in help_text


@pytest.mark.django_db(transaction=True)
def test_machine_editor_reconciles_file_edits_after_startup(admin_client, machine):
    from django.urls import reverse

    from archivebox.config.common import get_request_config
    from django_abx_config.configset import read_ini_config

    machine.config = {**machine.config, "TIMEOUT": 81}
    machine.save(update_fields=["config", "modified_at"])
    url = reverse("admin:machine_machine_change", args=[machine.pk])
    assert admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST).status_code == 200
    CONSTANTS.CONFIG_FILE.write_text("[ARCHIVING_CONFIG]\nTIMEOUT = 87\n")
    response = admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    machine.refresh_from_db()
    assert int(machine.config["TIMEOUT"]) == 87
    assert get_request_config(response.wsgi_request).TIMEOUT == 87
    Machine.objects.filter(pk=machine.pk).update(config={**machine.config, "TIMEOUT": 91})
    assert admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST).status_code == 200
    assert read_ini_config(CONSTANTS.CONFIG_FILE)["TIMEOUT"] == "91"


def test_find_config_source_prefers_machine_over_file(machine):
    machine.config = {"CHECK_SSL_VALIDITY": "true", "TIMEOUT": 83}
    machine.save(update_fields=["config"])
    CONSTANTS.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    CONSTANTS.CONFIG_FILE.write_text("[SERVER_CONFIG]\nCHECK_SSL_VALIDITY = true\n")

    assert core_views.find_config_source("CHECK_SSL_VALIDITY", {"CHECK_SSL_VALIDITY": False}) == "Machine"
    settings = get_config_with_sources(machine=machine)
    assert settings["CHECK_SSL_VALIDITY"] == {"value": True, "source": "Machine"}
    assert settings["WGET_TIMEOUT"] == {"value": 83, "source": "Machine"}


def test_live_config_value_view_priority_text_matches_runtime_precedence(admin_request, machine):
    machine.config = {"CHECK_SSL_VALIDITY": "true"}
    machine.save(update_fields=["config"])
    CONSTANTS.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    CONSTANTS.CONFIG_FILE.write_text("[SERVER_CONFIG]\nCHECK_SSL_VALIDITY = true\n")
    context = unwrap(core_views.live_config_value_view)(
        admin_request("/admin/environment/config/CHECK_SSL_VALIDITY/"),
        key="CHECK_SSL_VALIDITY",
    )
    section = context["data"][0]

    assert section["fields"]["Currently read from"] == "Machine"
    assert section["fields"]["Value"] is True
    help_text = section["help_texts"]["Currently read from"]
    help_text = help_text.split("<ol>")[1]
    assert help_text.index("Environment") < help_text.index("Machine") < help_text.index("File") < help_text.index("Default")
    assert "Configuration Sources (highest priority first):" in section["help_texts"]["Value"]
