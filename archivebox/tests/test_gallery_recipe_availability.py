from archivebox.tests import require
import importlib.util
import json
import os
import sys
import shutil
import subprocess
from pathlib import Path

import pytest
from django.urls import reverse

from archivebox.core.models import ArchiveResult, Snapshot


def test_gallery_model_preview_failure_retains_only_a_classification():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required to test the gallery helper")
    helper = Path(__file__).resolve().parents[2] / "bin/screenshot_gallery_helpers.js"
    probe = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const { modelPreviewState } = require(process.argv[1]);
const prefix = 'Unable to render model: ';
let alertReads = 0;
function state(canvas, status = '', retainFailure = true) {
  const document = {
    querySelector(selector) {
      if (selector === '#model') return canvas;
      assert.equal(selector, '#status[role="alert"]');
      alertReads++;
      return { textContent: status };
    }
  };
  return vm.runInNewContext(`(${modelPreviewState})(${retainFailure})`, {document});
}
const ready = { dataset: { state: 'ready', renderedTriangles: '3' }, clientWidth: 1, clientHeight: 1 };
assert.equal(state(ready), true);
assert.equal(state({...ready, clientHeight: 0}), false);
assert.equal(state(undefined), false);
assert.equal(alertReads, 0);
const failed = { dataset: { state: 'error' } };
const markers = [
  ['THREE.WebGLRenderer: Error creating WebGL context.', 'webgl_context'],
  ['THREE.WebGLRenderer: Error creating WebGL context with your selected attributes.', 'webgl_context'],
  ['fetch for "https://private.example/model?token=private-token" responded with 404: private-details', 'fetch_http_error'],
  ['Failed to fetch', 'fetch_network_error'],
  ['Offset is outside the bounds of the DataView', 'invalid_model_data'],
  ['Model contains no bounded geometry', 'empty_geometry'],
  ['arbitrary private-message', 'unknown'],
  ['x'.repeat(520) + 'Failed to fetch', 'unknown'],
];
for (const [message, expected] of markers) {
  assert.equal(JSON.stringify(state(failed, prefix + message)), JSON.stringify({failure: expected}));
}
assert.equal(JSON.stringify(state(failed, 'Failed to fetch')), '{"failure":"unknown"}');
const previousReads = alertReads;
assert.equal(JSON.stringify(state(failed, prefix + 'Failed to fetch', false)), '{"failure":"unknown"}');
assert.equal(alertReads, previousReads);
"""
    result = subprocess.run(
        [node, "-e", probe, str(helper)],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("setup", [False, True])
def test_gallery_puppeteer_launch_uses_configured_webgl_and_proxy(tmp_path, setup):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required to test the gallery helper")
    helper = Path(__file__).resolve().parents[2] / "bin/screenshot_gallery_helpers.js"
    preload = tmp_path / "puppeteer-stub.cjs"
    preload.write_text(
        """
const Module = require('node:module');
const load = Module._load;
Module._load = function(name, ...args) {
  if (name !== 'puppeteer') return load.call(this, name, ...args);
  return {
    launch(options) {
      console.log(JSON.stringify(options.args));
      throw new Error('owned Puppeteer launch stub');
    },
  };
};
""",
    )
    proxy = "--proxy-server=http://proxy.invalid:3128"
    bypass = "--proxy-bypass-list=*.invalid;*.test"
    rules = "MAP *.archivebox.localhost 127.0.0.1,MAP archivebox.localhost 127.0.0.1"
    env = {
        **os.environ,
        "CHROME_BINARY": node,
        "CHROME_ARGS_EXTRA": json.dumps(
            [
                "--use-angle=default",
                "--use-gl=angle",
                "--proxy-server=http://old-proxy.invalid:3128",
                "--use-angle=swiftshader-webgl",
                "--enable-unsafe-swiftshader",
                "--enable-unsafe-swiftshader",
                proxy,
                bypass,
                "--no-proxy-server",
                "--no-sandbox",
                "--host-resolver-rules=MAP * 127.0.0.1",
            ],
        ),
        "DISPLAY": ":1",
        "NODE_OPTIONS": "",
        "SCREENSHOT_HOST_RESOLVER_RULES": rules,
        "SCREENSHOT_USER_DATA_DIR": str(tmp_path / "profile"),
    }
    base_url = "http://admin.archivebox.localhost:5797"
    args = ["setup", base_url, "fixture", "prepare"] if setup else [base_url, str(tmp_path / "output.png")]
    result = subprocess.run(
        [node, "--require", str(preload), str(helper), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 1
    assert "owned Puppeteer launch stub" in result.stderr
    assert sorted(json.loads(result.stdout)) == sorted(
        [
            "--use-angle=swiftshader-webgl",
            "--use-gl=angle",
            "--enable-unsafe-swiftshader",
            proxy,
            bypass,
            f"--host-resolver-rules={rules}",
        ],
    )
    assert not (tmp_path / "profile").exists()


def test_gallery_recipe_settings_reach_the_running_supervisor():
    helper = Path(__file__).resolve().parents[2] / "bin/screenshot_gallery_helpers.py"
    spec = importlib.util.spec_from_file_location("screenshot_gallery_helpers", helper)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    require(spec.loader).exec_module(module)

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
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    require(spec.loader).exec_module(module)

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
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    require(spec.loader).exec_module(module)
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
    # The installed plugin chooses the live feed. Check that the saved form
    # reflects its recipe even when the plugin updates its example.
    [recipe] = plan["importer_views"]
    example = recipe["settings_example"]
    url = example["settings"]["IMPORTER_RSS_URL"]
    assert url and example["name"]
    assert url not in new_response.context["form"]["setting_IMPORTER_RSS_URL"].value()
    assert edit_response.context["form"]["setting_IMPORTER_RSS_URL"].value() == url
    assert edit_response.context["form"]["name"].value() == example["name"]
    assert edit_response.context["form"]["schedule"].value() == "0 0 * * *"
    saved = ImporterSource.objects.get()
    assert saved.next_run_at is None and not saved.enabled
    assert not ImporterRun.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_gallery_preview_selects_the_untitled_original_url(configured_single_domain_admin, live_server, browser_runtime, admin_user):
    from archivebox.crawls.models import Crawl

    original = "https://news.ycombinator.com/news?p=2"
    homepage = "https://news.ycombinator.com/"
    crawl = Crawl.objects.create(urls=f"{original}\n{homepage}", created_by=admin_user)
    intended = Snapshot.objects.create(url=original, crawl=crawl, status=Snapshot.StatusChoices.SEALED)
    other = Snapshot.objects.create(url=homepage, title="Hacker News", crawl=crawl, status=Snapshot.StatusChoices.SEALED)
    helper = Path(__file__).resolve().parents[2] / "bin/screenshot_gallery_helpers.js"
    listing = live_server.url + reverse("admin:core_snapshot_changelist") + "?domain=news.ycombinator.com"
    probe = r"""
const assert = require('node:assert/strict');
const {snapshotAuthUrl} = require(process.argv[1]);
const {listing, original, intended, other, username, chrome} = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
(async () => {
  const browser = await require('puppeteer').launch({executablePath: chrome, headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage', '--disable-background-networking']});
  try {
    const page = await browser.newPage();
    await page.goto(listing, {waitUntil: 'domcontentloaded'});
    await page.type('[name="username"]', username);
    await page.type('[name="password"]', 'testpassword');
    await Promise.all([page.waitForNavigation({waitUntil: 'domcontentloaded'}), page.click('input[type="submit"]')]);
    const auth = await snapshotAuthUrl(page, listing, original);
    const rows = await page.$$eval('#result_list input.action-select', inputs => inputs.map(input => input.value));
    assert.deepEqual(rows, [other, intended]);
    assert.equal(auth.searchParams.get('snapshot'), intended);
    assert.equal(auth.searchParams.get('next'), '/news?p=2');
    await assert.rejects(snapshotAuthUrl(page, listing, 'https://news.ycombinator.com/newest'), /no matching snapshot to open/);
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run(
        [str(browser_runtime["node_binary"]), "-e", probe, str(helper)],
        env={**os.environ, "NODE_PATH": str(browser_runtime["node_path"])},
        input=json.dumps(
            {
                "listing": listing,
                "original": original,
                "intended": str(intended.pk),
                "other": str(other.pk),
                "username": admin_user.username,
                "chrome": str(browser_runtime["chrome_binary"]),
            },
        ),
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert result.returncode == 0, result.stderr


def test_gallery_availability_is_scoped_to_plugin_views(tmp_path):
    helper = Path(__file__).resolve().parents[2] / "bin/screenshot_gallery_helpers.py"
    spec = importlib.util.spec_from_file_location("screenshot_gallery_helpers", helper)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    require(spec.loader).exec_module(module)
    plan = module.plugin_screenshot_plan()
    report = tmp_path / "unavailable.txt"
    failed = ["Snapshot View (twocaptcha)", "Snapshot View (screenshot)", "RSS importer settings"]
    module.record_unavailable_views(plan, failed, report)
    assert module.unavailable_names(report) == failed
    outcomes = module.unavailable_recipe_outcomes(failed, {"Snapshot View (puppeteer)"})
    assert {view for item in outcomes.values() for view in item["views"]} == {module.view_slug(name) for name in failed}
    for invalid in (["Login"], ["Unknown view"], failed * 2):
        with pytest.raises(ValueError):
            module.unavailable_recipe_outcomes(invalid, set())
    with pytest.raises(ValueError):
        module.unavailable_recipe_outcomes(failed, {failed[0]})
    with pytest.raises(ValueError):
        module.record_unavailable_views(plan, ["Admin dashboard"], report)
    assert module.unavailable_names(report) == failed
    # A plugin can have no fresh images. Core must still supply a real gallery.
    module.validate("twocaptcha", [], tmp_path, {}, failed[:1])
    with pytest.raises(ValueError):
        module.validate("base", [], tmp_path, {}, failed[1:])
    assert module.public_views(plan)["twocaptcha"] == {failed[0]}
    assert list(module.recipes(plan, split=True))


def test_split_gallery_reports_worker_detail_without_skipping_login(tmp_path):
    helper = Path(__file__).resolve().parents[2] / "bin/screenshot_gallery_helpers.py"
    plan = tmp_path / "plan.json"
    report = tmp_path / "missing.txt"
    plan.write_bytes(subprocess.check_output([sys.executable, str(helper), "plugin-plan"]))
    for name in ("Worker detail", "Public snapshot list", "Login", "Admin dashboard", "Unknown view"):
        result = subprocess.run(
            [sys.executable, str(helper), "unavailable", str(plan), str(report), name],
            env={**os.environ, "UI_SCREENSHOT_SPLIT_PUBLIC": "1"},
        )
        assert (result.returncode == 0) == (name == "Worker detail")
    assert report.read_text().splitlines() == ["Worker detail"]
