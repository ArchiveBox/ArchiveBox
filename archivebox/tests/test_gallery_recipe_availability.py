import importlib.util
from pathlib import Path

import pytest

from archivebox.core.models import ArchiveResult, Snapshot


def test_gallery_recipe_settings_reach_the_running_supervisor():
    helper = Path(__file__).resolve().parents[2] / "bin/screenshot_gallery_helpers.py"
    spec = importlib.util.spec_from_file_location("screenshot_gallery_helpers", helper)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    plan = module.plugin_screenshot_plan()
    config, persona_overrides = module.capture_settings(plan, ["puppeteer"])
    assert config["PUPPETEER_SCRIPT"]
    assert persona_overrides["PUPPETEER_SCRIPT"] == config["PUPPETEER_SCRIPT"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("snapshot_status", "owner_status", "expected"),
    [
        (Snapshot.StatusChoices.SEALED, ArchiveResult.StatusChoices.FAILED, True),
        (Snapshot.StatusChoices.SEALED, ArchiveResult.StatusChoices.NORESULTS, True),
        (Snapshot.StatusChoices.SEALED, ArchiveResult.StatusChoices.SUCCEEDED, False),
        (Snapshot.StatusChoices.SEALED, ArchiveResult.StatusChoices.SKIPPED, False),
        (Snapshot.StatusChoices.STARTED, ArchiveResult.StatusChoices.FAILED, False),
    ],
)
def test_unavailable_gallery_recipe_uses_sealed_plugin_result(snapshot, tmp_path, snapshot_status, owner_status, expected):
    helper = Path(__file__).resolve().parents[2] / "bin/screenshot_gallery_helpers.py"
    spec = importlib.util.spec_from_file_location("screenshot_gallery_helpers", helper)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    owner = "wget"
    view = f"Snapshot View ({owner})"
    Snapshot.objects.filter(pk=snapshot.pk).update(status=snapshot_status)
    ArchiveResult.objects.create(snapshot=snapshot, plugin=owner, hook_name="on_Snapshot__06_wget", status=owner_status)
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="chrome",
        hook_name="on_Snapshot__30_chrome_navigate",
        status=ArchiveResult.StatusChoices.FAILED,
        notes="HTTP 403: document request failed",
    )
    plan = {"overrides": {owner: {"url": snapshot.url}}, "owned_views": {view: owner}}
    report = tmp_path / "unavailable.txt"
    assert module.record_unavailable_recipe(plan, snapshot.pk, owner, snapshot.url, report) is expected
    if expected:
        assert report.read_text() == f"{view}\n"
        required = "Admin dashboard"
        plan["overrides"][owner]["outputs"] = [{"name": required}]
        plan["owned_views"][required] = owner
        with pytest.raises(ValueError, match="plugin-owned view"):
            module.record_unavailable_recipe(plan, snapshot.pk, owner, snapshot.url, report)
        assert report.read_text() == f"{view}\n"
    else:
        assert not report.exists()


@pytest.mark.django_db
def test_gallery_captures_new_and_saved_importer_configuration(admin_client, monkeypatch):
    from archivebox.importers.models import ImporterRun, ImporterSource

    helper = Path(__file__).resolve().parents[2] / "bin/screenshot_gallery_helpers.py"
    spec = importlib.util.spec_from_file_location("screenshot_gallery_helpers", helper)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv("UI_SCREENSHOT_PLUGINS", "importer_rss")

    plan = module.plugin_screenshot_plan()
    assert plan["required"] == ["RSS importer settings", "Add RSS importer"]
    assert len(plan["owned_views"]) == 2
    [create] = plan["config_views"]
    [edit] = module.prepare_importers("http://localhost", plan["importer_views"])
    name, _, edit_path, source, mode = edit.split("|")
    assert name == "RSS importer settings" and not mode
    assert source == create["source"]
    assert module.prepare_importers("http://localhost", plan["importer_views"]) == [edit]

    new_response = admin_client.get(create["path"])
    edit_response = admin_client.get(edit_path)
    assert new_response.status_code == edit_response.status_code == 200
    url = "https://news.ycombinator.com/rss"
    assert url not in new_response.context["form"]["setting_IMPORTER_RSS_URL"].value()
    assert edit_response.context["form"]["setting_IMPORTER_RSS_URL"].value() == url
    assert edit_response.context["form"]["name"].value() == "Hacker News RSS"
    assert edit_response.context["form"]["schedule"].value() == "0 0 * * *"
    saved = ImporterSource.objects.get()
    assert saved.next_run_at is None and not saved.enabled
    assert not ImporterRun.objects.exists()
