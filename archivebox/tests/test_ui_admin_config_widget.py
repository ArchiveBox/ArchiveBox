from archivebox.tests.conftest import set_machine_config
from archivebox.tests import require
from pathlib import Path

import pytest
from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.contrib.staticfiles import finders
from django.http import HttpResponse
from django.template.loader import render_to_string
from django.templatetags.static import static
from django.test import RequestFactory
from django.utils.html import strip_tags

from archivebox.base_models.admin import KeyValueWidget
from archivebox.config.common import get_config
from archivebox.core.middleware import AdminCookieIsolationMiddleware
from archivebox.core.setup_wizard import get_base_url_mismatch_context, get_setup_wizard_context
from archivebox.core.templatetags.core_tags import system_warnings_banner
from archivebox.core.health import HealthCheckView

STATIC_DIR = Path(__file__).parents[1] / "templates" / "static"
KEY_VALUE_JS = (STATIC_DIR / "key-value-editor.js").read_text() + Path(
    require(finders.find("django_key_value_editor/key-value-editor.js")),
).read_text()
SETUP_WIZARD_CSS = (STATIC_DIR / "setup_wizard.css").read_text()
SETUP_WIZARD_JS = (STATIC_DIR / "setup_wizard.js").read_text()


def test_key_value_widget_renders_enum_autocomplete_metadata():
    html = str(
        KeyValueWidget().render(
            "config",
            {"CHROME_WAIT_FOR": "load"},
            attrs={"id": "id_config"},
        ),
    )

    assert '"enum": ["domcontentloaded", "load", "networkidle0", "networkidle2"]' in html
    assert 'class="plugin-config-control kv-control"' in html
    assert static("django_key_value_editor/key-value-editor.css") in str(KeyValueWidget().media)
    assert 'class="kv-help"' in html
    assert static("key-value-editor.js") in str(KeyValueWidget().media)
    assert "configureValueInput" in KEY_VALUE_JS
    assert "describeMeta" in KEY_VALUE_JS
    assert "validateValueAgainstMeta" in KEY_VALUE_JS


def test_config_widget_reuses_schema_markup_without_reusing_values():
    import sys

    from django.utils.html import json_script

    KeyValueWidget(excluded_keys=frozenset({"CHROME_WAIT_FOR"})).render("first", {"TIMEOUT": 31})
    calls = []

    def observe(frame, event, arg):
        if event == "call" and frame.f_code is json_script.__code__:
            calls.append(frame.f_code.co_name)

    sys.setprofile(observe)
    try:
        html = str(KeyValueWidget(excluded_keys=frozenset({"CHROME_WAIT_FOR"})).render("second", {"TIMEOUT": 47}))
    finally:
        sys.setprofile(None)
    assert 'id="second_rows"' in html
    assert 'value="47"' in html
    assert 'value="31"' not in html
    assert '"CHROME_WAIT_FOR":' not in html
    assert '"CHROME_WAIT_FOR":' in str(KeyValueWidget().render("third", {}))
    assert calls == [], calls


def test_cold_config_widget_metadata_does_not_validate_live_values():
    import os

    from archivebox.config.common import config_field_metadata, find_config_section

    previous_timeout = os.environ.get("TIMEOUT")
    config_field_metadata.cache_clear()
    try:
        # Schema metadata must remain available to explain/edit invalid config.
        # Loading live settings for each field both hides the options here and
        # used to take seconds on the first admin change-form request.
        os.environ["TIMEOUT"] = "not-a-number"
        html = str(KeyValueWidget().render("config", {"TIMEOUT": "not-a-number"}, attrs={"id": "id_config"}))
        assert '"CHROME_WAIT_FOR":' in html
        assert '"enum": ["domcontentloaded", "load", "networkidle0", "networkidle2"]' in html
        assert "not-a-number" in html
        assert find_config_section("TIMEOUT") == "ARCHIVING_CONFIG"
        assert find_config_section("BASE_URL") == "SERVER_CONFIG"
        assert find_config_section("CHROME_WAIT_FOR") == "PLUGINS"
        assert find_config_section("UNKNOWN_CONFIG_KEY") == "DYNAMIC"
    finally:
        if previous_timeout is None:
            os.environ.pop("TIMEOUT", None)
        else:
            os.environ["TIMEOUT"] = previous_timeout
        config_field_metadata.cache_clear()


def test_config_widget_metadata_flattens_plugin_schemas_once():
    import cProfile
    from inspect import isfunction

    from archivebox.config import common
    from archivebox.plugins.discovery import plugins

    # Start cold even if another form has already checked sensitive settings.
    plugins.__dict__.pop("properties", None)
    common._plugin_sensitive_config_keys.cache_clear()
    common.config_field_metadata.cache_clear()
    KeyValueWidget._render_config_options.cache_clear()
    try:
        with cProfile.Profile() as profile:
            editor = str(KeyValueWidget().render("config", {"TIMEOUT": 47}))
        assert '"CHROME_WAIT_FOR":' in editor and 'value="47"' in editor
        flatten = type(plugins).properties.func
        assert isfunction(flatten)
        assert sum(item.callcount for item in profile.getstats() if item.code is flatten.__code__) == 1
        assert common.find_config_section("TIMEOUT") == "ARCHIVING_CONFIG"
        assert common.find_config_section("CHROME_WAIT_FOR") == "PLUGINS"
    finally:
        common.config_field_metadata.cache_clear()
        KeyValueWidget._render_config_options.cache_clear()


def test_key_value_widget_renders_numeric_and_pattern_constraints():
    html = str(KeyValueWidget().render("config", {}, attrs={"id": "id_config"}))

    assert '"minimum": 0' in html
    assert '"pattern": "^\\\\d+,\\\\d+$"' in html
    assert "Expected: " in KEY_VALUE_JS
    assert "Example: " in KEY_VALUE_JS
    assert "setValueValidationState" in KEY_VALUE_JS
    assert "coerceValueForStorage" in KEY_VALUE_JS


def test_key_value_widget_accepts_common_boolean_spellings():
    html = str(KeyValueWidget().render("config", {"CHECK_SSL_VALIDITY": "True"}, attrs={"id": "id_config"}))

    assert 'type="application/json"' in html
    assert "input.setAttribute('role', 'switch')" in KEY_VALUE_JS
    assert "raw.toLowerCase()" in KEY_VALUE_JS
    assert "lowered === 'true' || raw === '1'" in KEY_VALUE_JS
    assert "lowered === 'false' || raw === '0'" in KEY_VALUE_JS


def test_key_value_widget_shows_array_and_object_examples_and_binary_rules():
    html = str(KeyValueWidget().render("config", {"NODE_BINARY": "node"}, attrs={"id": "id_config"}))

    assert 'type="application/json"' in html
    assert 'Example: ["--extra-arg"]' in KEY_VALUE_JS
    assert "Example: wget or /usr/bin/wget" in KEY_VALUE_JS
    assert "validateBinaryValue" in KEY_VALUE_JS
    assert "meta.key.endsWith('_BINARY')" in KEY_VALUE_JS
    assert "Binary paths cannot contain quotes" in KEY_VALUE_JS


def test_key_value_widget_falls_back_to_binary_validation_for_unknown_binary_keys():
    html = str(
        KeyValueWidget().render(
            "config",
            {"NODE_BINARY": "/opt/homebrew/bin/node"},
            attrs={"id": "id_config"},
        ),
    )

    assert 'type="application/json"' in html
    assert "function getMetaForKey" in KEY_VALUE_JS
    assert "if (key.endsWith('_BINARY'))" in KEY_VALUE_JS
    assert "Path to binary executable" in KEY_VALUE_JS


def test_key_value_widget_prefills_known_config_values_from_query_string():
    html = str(KeyValueWidget().render("config", {}, attrs={"id": "id_config"}))

    assert 'type="application/json"' in html
    assert "new URLSearchParams(window.location.search)" in KEY_VALUE_JS
    assert "prefillConfigFromQuery" in KEY_VALUE_JS
    assert "configMeta[key]" in KEY_VALUE_JS
    assert "configureValueInput(match, value)" in KEY_VALUE_JS
    assert "params.forEach(function(value, key)" in KEY_VALUE_JS
    assert "configMeta[key]" in KEY_VALUE_JS
    assert "consumedConfigKeys.forEach" in KEY_VALUE_JS
    assert "window.history.replaceState(null, '', cleanUrl.pathname + cleanUrl.search + cleanUrl.hash)" in KEY_VALUE_JS


@pytest.mark.parametrize("enabled", [True, False])
def test_setup_wizard_shows_effective_wayback_setting(enabled):
    config = get_config(include_machine=False).model_copy(update={"ARCHIVEDOTORG_ENABLED": enabled})
    context = get_setup_wizard_context(None, config)
    html = render_to_string("core/setup_wizard.html", context)
    assert ('id="archivebox-setup-archivedotorg" type="checkbox" checked' in html) is enabled
    assert 'id="archivebox-setup-archivedotorg" type="checkbox"' in html
    assert "Private and unlisted snapshots are never submitted." in html


@pytest.mark.django_db
def test_setup_wizard_uses_persisted_wayback_setting_for_admin(admin_user):

    set_machine_config(ARCHIVEDOTORG_ENABLED=False)
    request = RequestFactory().get("/admin/", HTTP_HOST="archivebox.example.test")
    request.user = admin_user
    context = get_setup_wizard_context(request, get_config(include_machine=False, include_file=False))
    assert context["can_configure"]
    assert context["archivedotorg_enabled"] is False


@pytest.mark.django_db
def test_machine_review_saves_wayback_opt_out(admin_client):
    import json

    from django.urls import reverse

    from archivebox.machine.forms import MachineAdminForm
    from archivebox.machine.models import Machine
    from archivebox.tests.conftest import ADMIN_TEST_HOST

    machine = Machine.current()
    assert get_config(machine=machine)["ARCHIVEDOTORG_ENABLED"] is True
    url = reverse("admin:machine_machine_change", args=[machine.pk])
    data = MachineAdminForm(instance=machine).initial
    data.update(
        config=json.dumps(machine.config),
        stats=json.dumps(machine.stats),
        settings_editor="1",
        settings_changed="ARCHIVEDOTORG_ENABLED",
        plugin_config__archivedotorg__ARCHIVEDOTORG_ENABLED="false",
        _continue="1",
    )
    response = admin_client.post(url, data, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 302, response.context["adminform"].form.errors
    machine.refresh_from_db()
    assert machine.config is not None
    assert machine.config["ARCHIVEDOTORG_ENABLED"] is False
    assert get_config(machine=machine)["ARCHIVEDOTORG_ENABLED"] is False


@pytest.mark.django_db
def test_machine_setup_can_save_and_open_storage(admin_client):
    import json

    from django.urls import reverse

    from archivebox.machine.forms import MachineAdminForm
    from archivebox.machine.models import Machine
    from archivebox.tests.conftest import ADMIN_TEST_HOST

    machine = Machine.current()
    url = reverse("admin:machine_machine_change", args=[machine.pk])
    assert b'name="_storage"' not in admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST).content
    access = {"BASE_URL": "http://archivebox.localhost:8000", "SERVER_SECURITY_MODE": "safe-subdomains-fullreplay"}
    review = admin_client.get(url, access, HTTP_HOST=ADMIN_TEST_HOST)
    assert b'name="_storage"' in review.content
    data = MachineAdminForm(instance=machine).initial
    data.update(config=json.dumps({**(machine.config or {}), **access}), stats=json.dumps(machine.stats), _storage="1")
    response = admin_client.post(url, data, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 302, response.context["adminform"].form.errors
    assert response.url == reverse("storage:index")
    machine.refresh_from_db()
    assert machine.config is not None
    assert machine.config["BASE_URL"] == access["BASE_URL"]


def test_unconfigured_superuser_banner_uses_browser_assisted_setup_wizard():
    html = render_to_string(
        "core/system_warnings_banner.html",
        {
            "mode": "unconfigured",
            "can_configure": True,
            "canonical_host": "archivebox.example.test:5797",
            "suggested_base_url": "http://archivebox.example.test:5797",
            "machine_admin_url": "/admin/machine/machine/current/change/",
            "public_index": True,
            "public_add_view": False,
            "permissions": "private",
            "archivedotorg_enabled": True,
        },
    )

    assert html.count('id="archivebox-setup-wizard"') == 1
    assert 'id="archivebox-system-warning-banner"' not in html
    assert "⚠ base_url not set" not in html
    assert "Set up ArchiveBox <code>archivebox.example.test:5797</code>" in html
    from lxml import html as html_parser

    rows = html_parser.fromstring(html).xpath("//details[@data-section]")
    assert [row.get("data-section") for row in rows] == ["ingress", "auth", "permissions", "storage", "providers", "persona"]
    assert not any("open" in row.attrib for row in rows)
    assert [row.get("data-status") for row in rows] == ["pending", "ready", "ready", "ready", "optional", "optional"]
    assert [row.find("summary").text.strip() for row in rows] == [
        "Ingress: How you access your ArchiveBox Server's main HTTP URL",
        "Auth: Sign-in method & password reset setup",
        "Permissions: Which users can see captures and submit new URLs",
        "Storage: Where your data is stored",
        "AI: Setup Inference Providers for AI-Based Features (Optional)",
        "Persona: Logins & configurations used during archiving",
    ]
    assert all(row.findtext("summary/small") for row in rows)
    assert rows[-1].findtext("summary/small") == "Browser sync and crawl limits"
    for key in ("BASE_URL", "SERVER_SECURITY_MODE", "PUBLIC_ADD_VIEW", "PERMISSIONS"):
        assert f'data-setting="{key}"' in html
    assert "data-auth" in html
    assert 'data-src="/admin/storage/setup/?setup=1"' in html
    assert 'data-src="/admin/importers/?setup=1"' in html
    assert "#plugin-panel-system-crawl_defaults" in html
    assert 'id="archivebox-setup-public-index"' not in html
    assert 'id="archivebox-setup-archivedotorg" type="checkbox" checked' in html
    assert "Send public snapshots to the Wayback Machine" in html
    assert 'id="archivebox-setup-effective-mode"' in html
    assert 'id="archivebox-setup-browser-url"' in html
    assert 'id="archivebox-setup-configured-url"' in html
    assert 'id="archivebox-setup-url-match"' in html
    assert 'name="archivebox-hosting-location"' in html
    assert 'name="archivebox-dns-mode"' in html
    assert 'name="archivebox-tls-mode"' in html
    assert (
        html.index('name="archivebox-dns-mode" value="localhost"')
        < html.index(
            'name="archivebox-dns-mode" value="single"',
        )
        < html.index('name="archivebox-dns-mode" value="wildcard"')
    )
    assert (
        html.index('name="archivebox-tls-mode" value="localhost"')
        < html.index(
            'name="archivebox-tls-mode" value="none"',
        )
        < html.index('name="archivebox-tls-mode" value="single"')
        < html.index('name="archivebox-tls-mode" value="wildcard"')
    )
    assert 'id="archivebox-setup-later"' not in html
    assert 'id="archivebox-setup-review" disabled' in html
    assert "as BASE_URL below" not in html
    assert "Required:" not in html
    assert "safe-onedomain-nojsreplay" in SETUP_WIZARD_JS
    assert "simplest self-hosted setup" in html
    assert "safe-subdomains-fullreplay" in SETUP_WIZARD_JS
    assert "unsafe-onedomain-noadmin" in SETUP_WIZARD_JS
    assert "danger-onedomain-fullreplay" in SETUP_WIZARD_JS
    assert "Wildcard DNS" in html
    assert "Modern browsers support wildcard <code>*.archivebox.localhost</code> with no DNS or HTTPS setup required." in html
    assert "A archivebox.example.com" in html
    assert "JavaScript still runs during capture" in html
    assert "ArchiveBox blocks archived scripts when you view the saved page." in html
    assert "Wildcard TLS" in html
    assert "Never enable on-demand TLS or request individual certificates for snapshot subdomains." in html
    assert "Restart ArchiveBox after saving an HTTPS <code>BASE_URL</code> for the first time." in html
    assert "Cloudflare, Nginx Proxy Manager, Caddy, Traefik, Tailscale" in html
    assert "How will HTTPS traffic reach this ArchiveBox server?" in html
    assert "This mode is not allowed unless also using Single-domain DNS." in html
    assert "No TLS, private networks only" in html
    assert "trusted LAN, VPN, or private network" in html
    assert "In-browser WARC viewing will be disabled unless using <code>localhost</code> or HTTPS" in html
    assert "BASE_URL" in html
    assert "SERVER_SECURITY_MODE" in html
    assert "PUBLIC_INDEX" not in html
    assert "PUBLIC_SNAPSHOTS" not in html
    assert "PUBLIC_ADD_VIEW" in html
    assert "saved URLs may contain private share tokens or other secrets" in SETUP_WIZARD_JS
    assert "Staff with Add Crawl permission can submit URLs." in SETUP_WIZARD_JS
    assert "Anonymous submissions" not in SETUP_WIZARD_JS
    assert "PERMISSIONS" in html
    assert "/admin/machine/machine/current/change/" in html
    assert "setup_wizard.css" in html
    assert 'data-status-id="archivebox-setup-hosting-status"' in html
    assert 'aria-controls="archivebox-setup-hosting-options"' in html
    assert 'data-status-id="archivebox-setup-dns-status"' in html
    assert 'aria-controls="archivebox-setup-dns-options"' in html
    assert 'data-status-id="archivebox-setup-tls-status"' in html
    assert 'aria-controls="archivebox-setup-tls-options"' in html
    assert f'src="{static("setup_wizard.js")}"' in html


def test_first_admin_setup_suppresses_unconfigured_warning():
    assert system_warnings_banner({"first_admin_setup": True}) == {"mode": ""}


def test_setup_wizard_assets_enforce_selection_and_access_requirements():
    assert "border-color:#15803d; background:light-dark(#f0fdf4, #203e34)" in SETUP_WIZARD_CSS
    assert "accent-color:light-dark(#15803d, #81d7aa)" in SETUP_WIZARD_CSS
    assert "#archivebox-setup-title code { font-size:inherit; line-height:inherit; }" in SETUP_WIZARD_CSS
    assert ".abx-question.is-collapsed .abx-question-options { display:none; }" in SETUP_WIZARD_CSS
    assert ".abx-question.is-collapsed { padding:8px 12px 10px; }" in SETUP_WIZARD_CSS
    assert ".abx-question.is-collapsed .abx-question-status { margin:0; padding:3px 6px 0; background:transparent; }" in SETUP_WIZARD_CSS
    assert ".abx-question legend { box-sizing:border-box; width:100%;" in SETUP_WIZARD_CSS
    assert "flex:0 0 22px" in SETUP_WIZARD_CSS
    assert ".abx-question.is-valid legend { background:light-dark(#f0fdf4, #203e34); }" in SETUP_WIZARD_CSS
    assert ".abx-question.is-valid { border-color:#15803d; background:light-dark(#f0fdf4, #203e34)" in SETUP_WIZARD_CSS
    assert ".abx-question.is-invalid { border-color:light-dark(#dc2626, #ff9996);" in SETUP_WIZARD_CSS

    assert "updateQuestionDefaults" not in SETUP_WIZARD_JS
    assert "function initializeQuestionSections()" in SETUP_WIZARD_JS
    assert "var isValid = statusText.indexOf('✅') === 0" in SETUP_WIZARD_JS
    assert "var isInvalid = statusText.indexOf('❌') === 0" in SETUP_WIZARD_JS
    assert "if (isValid) setCollapsed(true)" in SETUP_WIZARD_JS
    assert "if (isInvalid) setCollapsed(false)" in SETUP_WIZARD_JS
    assert "toggle.setAttribute('aria-expanded', collapsed ? 'false' : 'true')" in SETUP_WIZARD_JS
    assert "toggleIcon.textContent = collapsed ? '▸' : '▾'" in SETUP_WIZARD_JS
    assert "canonicalHost" not in SETUP_WIZARD_JS
    assert "Browser URL matches BASE_URL." in SETUP_WIZARD_JS
    assert "Browser URL matches admin.BASE_URL as expected." in SETUP_WIZARD_JS
    assert "Browser URL does not match BASE_URL" in SETUP_WIZARD_JS
    assert "saved URLs may contain private share tokens or other secrets." in SETUP_WIZARD_JS
    assert "archive intranet URLs" in SETUP_WIZARD_JS
    assert "tlsMode === 'single' && dnsMode !== 'single'" in SETUP_WIZARD_JS
    assert "Single-domain HTTPS is only allowed with Single-domain DNS." in SETUP_WIZARD_JS
    assert "Never enable on-demand TLS or request individual snapshot certificates." in SETUP_WIZARD_JS
    assert "expectedBrowserOrigin: usesSubdomains ? adminOrigin : parsed.origin" in SETUP_WIZARD_JS
    assert "Waiting for a matching browser URL and valid setup options" in SETUP_WIZARD_JS
    assert "Finish the selected DNS, ingress, and TLS setup" in SETUP_WIZARD_JS

    for target in ("adminUrl", "apiUrl", "indexUrl"):
        assert f"probeUrl(preview.{target}" in SETUP_WIZARD_JS
    assert "wildcardHealthUrl" not in SETUP_WIZARD_JS
    assert "results.wildcard" not in SETUP_WIZARD_JS
    assert "var coreReachable = results.admin && results.api && results.index && results.web && results.snapshot;" in SETUP_WIZARD_JS
    assert "probeUrl(webOrigin + '/web/https://example.com'" not in SETUP_WIZARD_JS
    assert "credentials: 'omit'" in SETUP_WIZARD_JS
    assert "function probeUrl(url, generation, requireArchiveBoxHealth)" in SETUP_WIZARD_JS
    assert "mode: requireArchiveBoxHealth ? 'cors' : 'no-cors'" in SETUP_WIZARD_JS
    assert "response.ok && response.headers.get('X-ArchiveBox-Health') === 'OK'" in SETUP_WIZARD_JS
    for target in ("webHealthUrl", "snapshotHealthUrl", "originalHealthUrl"):
        assert f"probeUrl(preview.{target}, generation, true)" in SETUP_WIZARD_JS


def test_health_check_is_identifiable_across_ingress_origins():
    response = HealthCheckView.as_view()(RequestFactory().get("/health/"))

    assert response.status_code == 200
    assert isinstance(response, HttpResponse)
    assert response.content == b"OK"
    assert response["Access-Control-Allow-Origin"] == "*"
    assert response["Access-Control-Expose-Headers"] == "X-ArchiveBox-Health"
    assert response["X-ArchiveBox-Health"] == "OK"


@pytest.mark.parametrize(
    ("request_host", "secure", "expected_display_host"),
    (
        ("admin.archivebox.localhost:5797", False, "archivebox.localhost:5797"),
        ("127.0.0.1:5797", False, "archivebox.localhost:5797"),
        ("0.0.0.0:5797", False, "archivebox.localhost:5797"),
        ("archivebox.io:80", False, "archivebox.io"),
        ("archivebox.io:443", True, "archivebox.io"),
        ("192.0.2.10:443", True, "192.0.2.10"),
    ),
)
def test_unconfigured_banner_displays_canonical_url_host(request_host, secure, expected_display_host):
    request = RequestFactory().get("/admin/", secure=secure, HTTP_HOST=request_host)
    request.user = AnonymousUser()

    context = get_setup_wizard_context(request, get_config(include_machine=False))

    assert context["display_host"] == expected_display_host


def test_unconfigured_banner_honors_forwarded_https_from_ingress():
    request = RequestFactory().get(
        "/admin/",
        HTTP_HOST="archivebox.example.test",
        HTTP_X_FORWARDED_PROTO="https",
    )
    request.user = AnonymousUser()

    context = get_setup_wizard_context(request, get_config(include_machine=False))

    assert context["suggested_base_url"] == "https://archivebox.example.test"


@pytest.mark.parametrize(
    ("base_url", "request_host"),
    (
        ("", "archivebox.example.test:18443"),
        ("http://archivebox.localhost:5797", "admin.archivebox.localhost:18010"),
    ),
)
def test_admin_cookie_isolation_accepts_first_run_and_external_port_mapping(base_url, request_host):
    config = get_config(include_machine=False).model_copy(
        update={"BASE_URL": base_url, "SERVER_SECURITY_MODE": "auto"},
    )
    request = RequestFactory().get("/admin/login/", HTTP_HOST=request_host)
    setattr(request, "archivebox_config", config)
    response = HttpResponse()
    response.set_cookie(settings.CSRF_COOKIE_NAME, "test-token")

    actual_response = AdminCookieIsolationMiddleware(lambda _request: response)(request)

    assert settings.CSRF_COOKIE_NAME in actual_response.cookies


def test_unconfigured_banner_does_not_show_setup_wizard_to_non_superusers():
    html = render_to_string(
        "core/system_warnings_banner.html",
        {
            "mode": "unconfigured",
            "can_configure": False,
            "suggested_base_url": "http://archivebox.example.test:5797",
        },
    )

    assert 'id="archivebox-setup-wizard"' not in html
    assert html.count('id="archivebox-system-warning-banner"') == 1
    assert strip_tags(html).strip() == "First-time setup not complete, sign up or log in as an admin to continue"


@pytest.mark.parametrize(
    ("context", "expected_text"),
    (
        ({"mode": "low_disk", "free_gb": "0.50"}, "Only <code"),
        ({"mode": "high_memory", "mem_pct": "97.0"}, "Virtual memory at"),
        ({"mode": "high_load", "load_15": "8.0", "load_threshold": 6, "cpu_count": 2}, "15-min loadavg"),
        ({"mode": "unsafe"}, "ArchiveBox single-domain mode"),
    ),
)
def test_system_warning_modes_share_one_banner(context, expected_text):
    html = render_to_string("core/system_warnings_banner.html", context)

    assert html.count('id="archivebox-system-warning-banner"') == 1
    assert expected_text in html
    if context["mode"] == "low_disk":
        assert "new captures wait for 1 GiB free" in html


def test_configured_base_url_mismatch_banner_links_to_configured_origin():
    config = get_config(include_machine=False).model_copy(
        update={"BASE_URL": "https://archivebox.example.test", "SERVER_SECURITY_MODE": "safe-onedomain-nojsreplay"},
    )
    request = RequestFactory().get("/admin/", HTTP_HOST="archivebox.internal:5797")
    request.user = AnonymousUser()

    context = get_base_url_mismatch_context(request, config)
    assert context == {
        "mode": "base_url_mismatch",
        "browser_url": "http://archivebox.internal:5797",
        "configured_base_url": "https://archivebox.example.test",
    }
    assert system_warnings_banner({"CONFIG": config, "request": request}) == context

    html = render_to_string("core/system_warnings_banner.html", context)
    assert "base_url mismatch" in html
    assert "This address differs from the configured BASE_URL." in html
    assert "Canonical address:" in html
    assert "Editing disabled" not in html
    assert 'href="https://archivebox.example.test"' in html
    assert ">https://archivebox.example.test</a>" in html


def test_configured_base_url_accepts_its_isolated_admin_subdomain():
    config = get_config(include_machine=False).model_copy(
        update={"BASE_URL": "https://archivebox.example.test", "SERVER_SECURITY_MODE": "safe-subdomains-fullreplay"},
    )
    request = RequestFactory().get("/admin/", secure=True, HTTP_HOST="admin.archivebox.example.test")
    request.user = AnonymousUser()

    assert get_base_url_mismatch_context(request, config) is None


def test_configured_onedomain_base_url_warns_on_admin_alias():
    config = get_config(include_machine=False).model_copy(
        update={"BASE_URL": "https://archivebox.example.test", "SERVER_SECURITY_MODE": "safe-onedomain-nojsreplay"},
    )
    request = RequestFactory().get("/admin/", secure=True, HTTP_HOST="admin.archivebox.example.test")
    request.user = AnonymousUser()

    assert require(get_base_url_mismatch_context(request, config))["mode"] == "base_url_mismatch"


def test_configured_base_url_mismatch_banner_hidden_on_public_web_alias():
    config = get_config(include_machine=False).model_copy(
        update={"BASE_URL": "https://archivebox.example.test", "SERVER_SECURITY_MODE": "safe-onedomain-nojsreplay"},
    )
    request = RequestFactory().get("/public/", secure=True, HTTP_HOST="web.archivebox.example.test")
    request.user = AnonymousUser()

    # The underlying mismatch remains visible to routing/security code; only
    # this banner is suppressed on the conventional read-only web alias.
    assert require(get_base_url_mismatch_context(request, config))["mode"] == "base_url_mismatch"
    assert system_warnings_banner({"CONFIG": config, "request": request})["mode"] != "base_url_mismatch"


def test_auto_onedomain_mode_is_not_reported_as_unsafe():
    config = get_config(include_machine=False).model_copy(
        update={"BASE_URL": "http://archivebox.example.test", "SERVER_SECURITY_MODE": "auto"},
    )

    assert config.USES_SUBDOMAIN_ROUTING is False
    assert system_warnings_banner({"CONFIG": config})["mode"] != "unsafe"


@pytest.mark.django_db(transaction=True)
def test_config_widget_preserves_untouched_json_values_on_save(admin_user, crawl, live_server, browser_runtime):
    import json
    import os
    from urllib.parse import urlsplit

    from django.urls import reverse
    from playwright.sync_api import expect, sync_playwright

    original = {
        "DELETE_AFTER": "0",
        "CHROME_DELAY_AFTER_LOAD": 0.0,
        "CUSTOM_LEADING_ZERO": "001",
        "CUSTOM_SPACES": "  keep spaces  ",
        "CUSTOM_BIG_INTEGER": 9007199254740993,
        "CUSTOM_NESTED": {"number": 9007199254740993, "fraction": 0.0},
        "CUSTOM_FALSE": False,
        "CUSTOM_NULL": None,
        "CUSTOM_API_KEY": "local-test-write-only-secret",
        "CRAWL_MAX_SIZE": 10737418240,
    }
    crawl.config = original
    crawl.save(update_fields=["config"])
    crawl.refresh_from_db()
    original = dict(crawl.config)
    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    origin = f"http://admin.archivebox.localhost:{port}"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=[*browser_runtime["chrome_args"], "--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
        )
        try:
            page = browser.new_page(viewport={"width": 1200, "height": 1800})
            page.goto(f"{origin}/admin/login/")
            page.locator("#id_username").fill(admin_user.username)
            page.locator("#id_password").fill("testpassword")
            page.locator('input[type="submit"]').click()
            page.wait_for_url(f"{origin}/admin/")
            page.goto(origin + reverse("admin:crawls_crawl_change", args=[crawl.pk]) + "?CHECK_SSL_VALIDITY=True")
            config = page.locator("fieldset.crawl-admin-config")
            expect(config.locator(".key-value-rows")).to_be_hidden()
            config.locator(":scope > details > summary").click()
            assert isinstance(original["CUSTOM_API_KEY"], str)
            secret_in_page = original["CUSTOM_API_KEY"] in page.content()
            assert "CHECK_SSL_VALIDITY" not in page.url
            switch = config.locator(".key-value-row").filter(has=page.get_by_role("switch"))
            expect(switch.get_by_role("switch")).to_be_checked()
            expect(switch.locator(":scope > label")).to_have_text("Check SSL validity")
            switch.locator("summary").click()
            expect(switch.locator("details code").first).to_have_text("CHECK_SSL_VALIDITY")
            expect(config.locator(".kv-key:visible")).to_have_count(sum(key.startswith("CUSTOM_") for key in original))
            expect(config.locator(".key-value-row:has(.kv-key:visible) > label:visible")).to_have_count(0)
            config.locator("[data-add-config-row]").click()
            blank = config.locator(".key-value-row").last
            blank.locator(".kv-key").fill("CHROME_WAIT_FOR")
            blank.locator("select.kv-value").select_option("load")
            expect(blank.locator("select.kv-value")).to_have_value("load")
            expect(blank.get_by_role("link", name="Documentation")).to_have_attribute("href", "/admin/environment/config/CHROME_WAIT_FOR/")
            blank.locator(".kv-key").blur()
            expect(blank.locator(".kv-key")).to_be_hidden()
            expect(blank.locator(":scope > label")).to_have_text("Wait for")
            if directory := os.environ.get("ARCHIVEBOX_UI_SCREENSHOT_DIR"):
                editor = config.locator(".key-value-editor")
                editor.evaluate("editor => editor.scrollIntoView({block: 'center', behavior: 'instant'})")
                editor.screenshot(path=Path(directory) / "crawl-overrides.png")
            switch.locator("[data-remove-config-row]").click()
            blank.locator("[data-remove-config-row]").click()
            # The saved limit lives in Crawl Defaults. A new explicit override
            # must still use the same quantity editor and win on submission.
            expect(config.locator('.kv-key[value="CRAWL_MAX_SIZE"]')).to_have_count(0)
            config.locator("[data-add-config-row]").click()
            row = config.locator(".key-value-row").last
            row.locator(".kv-key").fill("CRAWL_MAX_SIZE")
            row.locator(".config-quantity-unit").select_option("TiB")
            row.locator(".config-quantity-value").fill("10")
            expect(row.locator(".kv-value")).to_have_value("10995116277760")
            page.get_by_role("toolbar", name="Actions").get_by_role("button", name="Save", exact=True).click()
            expect(page.locator(".messagelist")).to_contain_text("changed successfully")
        finally:
            browser.close()
    crawl.refresh_from_db()
    expected = {**original, "CRAWL_MAX_SIZE": 10995116277760}
    assert json.dumps(crawl.config, sort_keys=True) == json.dumps(expected, sort_keys=True)
    assert not secret_in_page


@pytest.mark.django_db
def test_setup_preserves_environment_settings(admin_client):
    import json
    import os
    import re
    from django.urls import reverse
    from archivebox.machine.forms import MachineAdminForm
    from archivebox.machine.models import Machine
    from archivebox.tests.conftest import ADMIN_TEST_HOST

    machine = Machine.current()
    assert machine.config is not None
    before = machine.config.copy()
    url = reverse("admin:machine_machine_change", args=[machine.pk]) + "?setup=1"
    env = {"PUBLIC_ADD_VIEW": "False", "EMAIL_HOST_PASSWORD": "never-render-this", "SAVE_ARCHIVEDOTORG": "False"}
    previous = {key: os.environ.get(key) for key in env}
    try:
        os.environ.update(env)
        page = admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
        assert page.status_code == 200
        assert b"never-render-this" not in page.content
        for key in env:
            assert f"Set by env <code>{key}</code>".encode() in page.content
        # An editable setting still needs to tell the admin which variable to set.
        assert b"Environment variable <code>EMAIL_PORT</code>" in page.content
        assert b"Set by env <code>EMAIL_PORT</code>" not in page.content

        def control(key):
            match = re.search(rf'<input[^>]*data-config-key="{key}"[^>]*>', page.content.decode())
            assert match
            name = re.search(r'name="([^"]+)"', match[0])
            assert name
            return name[1], "disabled" in match[0]

        fields = ("PUBLIC_ADD_VIEW", "EMAIL_HOST_PASSWORD", "ARCHIVEDOTORG_ENABLED")
        data = MachineAdminForm(instance=machine).initial
        data.update(stats=json.dumps(machine.stats), settings_editor="1", settings_changed=[*fields, "EMAIL_PORT"])
        data.pop("config", None)
        for key in fields:
            name, disabled = control(key)
            assert disabled, key
            data[name] = "true"
        port, disabled = control("EMAIL_PORT")
        assert not disabled
        data[port] = "2525"
        assert admin_client.post(url, data, HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
        machine.refresh_from_db()
        assert machine.config is not None
        assert machine.config["EMAIL_PORT"] == 2525
        for key in fields:
            assert machine.config is not None
            assert machine.config.get(key) == before.get(key)
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
