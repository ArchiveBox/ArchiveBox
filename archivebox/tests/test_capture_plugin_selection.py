import pytest
from django.urls import reverse

from archivebox.cli.archivebox_add import add
from archivebox.cli.archivebox_schedule import schedule
from archivebox.config.common import get_config
from archivebox.crawls.models import Crawl, CrawlSchedule
from archivebox.machine.models import Machine
from archivebox.personas.models import Persona
from archivebox.plugins.discovery import get_enabled_plugins
from archivebox.plugins.selection import parse_plugin_selection
from archivebox.services.process_service import normalize_process_env
from archivebox.tests.conftest import api_client_request
from archivebox.tests.test_ui_add_view import ADD_FORM_DEFAULTS, ADMIN_HOST

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize(
    ("defaults", "enabled", "disabled"),
    [
        ("", "archivewebpage", "responses"),
        ("title,archivewebpage", "archivewebpage", "responses"),
        ("title,responses", "responses", "archivewebpage"),
    ],
)
@pytest.mark.parametrize("source", ["cli", "web", "api", "schedule"])
def test_empty_capture_selection_inherits_configured_defaults(
    admin_client,
    admin_user,
    api_headers,
    httpserver_ipv4,
    defaults,
    enabled,
    disabled,
    source,
):
    machine = Machine.current()
    machine.config = {
        **(machine.config or {}),
        "PLUGINS": defaults,
        f"{enabled.upper()}_ENABLED": True,
        f"{disabled.upper()}_ENABLED": False,
    }
    machine.save(update_fields=["config"])
    Persona.get_or_create_default()

    def cli(path, **fields):
        crawl, _ = add(urls=[httpserver_ipv4.url_for(path)], bg=True, created_by_id=admin_user.pk, **fields)
        return crawl

    def web(path):
        url = httpserver_ipv4.url_for(path)
        response = admin_client.post(
            reverse("add"),
            data={**ADD_FORM_DEFAULTS, "crawl_max_concurrent_snapshots": "0", "url": url},
            HTTP_HOST=ADMIN_HOST,
        )
        assert response.status_code == 302
        return Crawl.objects.get(urls=url)

    if source == "cli":
        crawl = cli("/cli-empty", plugins="[]")
    elif source == "web":
        crawl = web("/web-empty")
    elif source == "api":
        response = api_client_request(
            admin_client,
            "post",
            "/api/v1/cli/add",
            payload={"urls": [httpserver_ipv4.url_for("/api")], "plugins": "[]", "index_only": True},
            headers=api_headers,
        )
        assert response.status_code == 200, response.content
        crawl = Crawl.objects.get(pk=response.json()["result"]["crawl_id"])
    else:
        result = schedule(add=True, every="daily", import_path=httpserver_ipv4.url_for("/schedule"), config={"PLUGINS": []})
        ids = result["created_schedule_ids"]
        assert isinstance(ids, list)
        (schedule_id,) = ids
        crawl = CrawlSchedule.objects.get(pk=schedule_id).enqueue()

    expected_config = get_config(crawl=cli("/cli-default"))
    expected = set(get_enabled_plugins(config=expected_config))
    assert enabled in expected and disabled not in expected
    effective = get_config(crawl=crawl)
    assert effective.PLUGINS == expected_config.PLUGINS
    assert set(get_enabled_plugins(config=effective)) == expected


def test_plugin_selector_normalizes_at_the_configuration_boundary():
    assert parse_plugin_selection("") is None
    assert parse_plugin_selection(" [] ") is None
    assert parse_plugin_selection([]) is None
    assert parse_plugin_selection(' ["Title", " title ", "wget"] ') == ["title", "wget"]
    assert parse_plugin_selection(" title , WGET, title ") == ["title", "wget"]
    env = normalize_process_env({"PLUGINS": "[]", "ARCHIVEWEBPAGE_ENABLED": "True", "RESPONSES_ENABLED": "False"})
    assert env == {"ARCHIVEWEBPAGE_ENABLED": "True", "RESPONSES_ENABLED": "False"}
