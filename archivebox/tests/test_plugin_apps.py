"""Installed plugin apps contribute native routes and existing UI slots."""

import pytest
from django.apps import apps
from django.urls import resolve

from archivebox.tests.conftest import ADMIN_TEST_HOST

pytestmark = pytest.mark.django_db(transaction=True)


def test_installed_app_owns_agent_and_importer_routes(admin_client):
    from archivebox.plugins.discovery import get_plugin_app, get_plugin_apps, get_plugin_catalog

    from archivebox.plugins.host import host

    app = get_plugin_app("opencode")
    assert app is not None and get_plugin_apps()["opencode"] is app
    for name, plugin in get_plugin_catalog().items():
        if (plugin.path / "apps.py").is_file():
            assert apps.get_app_config(f"abx_{name}").__class__.__module__ == f"abx_plugins.plugins.{name}.apps"
        expected = (plugin.path / "app.py").is_file() or (plugin.path / "app/__init__.py").is_file()
        assert getattr(get_plugin_app(name), "__name__", "") == (f"abx_plugins.plugins.{name}.app" if expected else "")
    assert resolve("/admin/agent/").func.__module__.startswith("abx_plugins.plugins.opencode.")
    custom = resolve("/admin/importers/custom/")
    assert custom.func.__module__.startswith("abx_plugins.plugins.opencode.")
    assert resolve("/admin/agent/opencode/pty/connect").view_name in app.get_websocket_views(host)
    assert admin_client.get("/admin/importers/custom/", HTTP_HOST=ADMIN_TEST_HOST).status_code == 405
    response = admin_client.get("/admin/importers/", HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    assert b'action="/admin/importers/custom/"' in response.content


def test_plugin_commands_are_native_cli_commands(initialized_archive):
    import json
    from archivebox.tests.conftest import run_archivebox_cmd

    help_result = run_archivebox_cmd(["plugin", "opencode", "--help"], check=True)
    assert "browser" in help_result.stdout
    assert "context" in help_result.stdout
    result = run_archivebox_cmd(["plugin", "opencode", "context", "--limit", "1"], check=True)
    context = json.loads(result.stdout)
    assert context["paths"]["collection"] == str(initialized_archive)
    assert context["limit_per_status"] == 1
    assert isinstance(context["browsers"], list)
    invalid = run_archivebox_cmd(["plugin", "opencode", "context", "--limit", "0"])
    assert invalid.returncode != 0
    assert "Traceback" not in invalid.stderr


def test_plugin_apps_use_django_app_registry():
    from django.apps import apps

    for name in ("opencode", "chrome_screencast"):
        app = apps.get_app_config(f"abx_{name}")
        assert app.name == f"abx_plugins.plugins.{name}"
        assert app.path.endswith(f"/plugins/{name}")


@pytest.mark.parametrize("app,route", [("linkhealth", "link-health"), ("storageaudit", "storage-audit")])
def test_removed_apps_are_not_installed_or_routed(admin_client, app, route):
    from django.apps import apps
    from django.core.management import get_commands

    assert not apps.is_installed(f"archivebox.{app}")
    assert app not in get_commands()
    assert admin_client.get(f"/admin/{route}/", HTTP_HOST=ADMIN_TEST_HOST).status_code == 404


def test_installed_storage_app_owns_admin_route(admin_client):
    assert getattr(resolve("/admin/storage/").func, "func").__module__.startswith("abx_plugins.plugins.storage.")
    assert admin_client.get("/admin/storage/", HTTP_HOST=ADMIN_TEST_HOST).status_code == 200


# Collect Django TestCase and pytest test classes from installed plugins. Host CI
# supplies its database and auth fixtures, while each plugin keeps its own
# permission checks alongside the adapters it ships.
def _collect_host_cases():
    from importlib import import_module
    from inspect import isclass
    from django.test import SimpleTestCase
    from archivebox.plugins.discovery import BUILTIN_PLUGINS_DIR

    for path in sorted(BUILTIN_PLUGINS_DIR.glob("*/archivebox/host_cases.py")):
        plugin = path.parents[1].name
        module = import_module(f"abx_plugins.plugins.{plugin}.archivebox.host_cases")
        for name, case in vars(module).items():
            if not isclass(case) or case.__module__ != module.__name__:
                continue
            if issubclass(case, SimpleTestCase) or name.startswith("Test"):
                globals()[f"Test_{plugin}_{name}"] = case


_collect_host_cases()
