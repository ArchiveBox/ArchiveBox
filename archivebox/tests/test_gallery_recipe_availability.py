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
    assert persona_overrides["PUPPETEER_TIMEOUT"] == config["PUPPETEER_TIMEOUT"]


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
