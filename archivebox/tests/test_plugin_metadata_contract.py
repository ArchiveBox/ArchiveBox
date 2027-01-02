"""Declared result semantics apply to live presentation and filesystem repair."""

import pytest

from archivebox.core.models import ArchiveResult, Snapshot
from archivebox.crawls.models import Crawl

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("snapshot_output_order", True),
        ("inputs", "content.html"),
        ("canonical_outputs", "html"),
        ("canonical_outputs", [{"@type": "MediaObject", "name": "html", "position": True}]),
        ("canonical_outputs", [{"@type": "ImageObject", "name": "", "position": 0}]),
        ("canonical_outputs", [{"name": "thumbnail", "position": 0}]),
        ("canonical_outputs", [{"@type": "ImageObject", "name": "thumbnail", "position": "0"}]),
        ("default_output_path", "../title.txt"),
        ("static_assets", {"wacz": ["../secret"]}),
        ("archive_result_aliases", ["wget"]),
        ("archive_result_aliases", ["chrome_extension_viewport"]),
    ],
)
def test_cli_rejects_invalid_presentation_metadata_at_discovery(initialized_archive, tmp_path, key, value):
    import json
    import shutil
    from pathlib import Path

    from abx_plugins import get_plugins_dir
    from archivebox.tests.conftest import cli_env, run_archivebox_cmd

    plugins = tmp_path / "plugins"
    title = shutil.copytree(Path(get_plugins_dir()) / "title", plugins / "title")
    path = title / "config.json"
    config = json.loads(path.read_text())
    config[key] = value
    path.write_text(json.dumps(config))

    result = run_archivebox_cmd(["plugin", "--help"], env=cli_env(ABX_PLUGINS_DIR=str(plugins)))
    assert result.returncode != 0, result.stdout
    assert f"title: {key}" in result.stderr


def test_text_result_is_not_treated_as_a_filename():
    assert ArchiveResult.resolve_embed_path("title", "report.html", {}) is None
    assert ArchiveResult.resolve_embed_path("dns", "192.0.2.1", {}) is None


def test_text_result_rescan_recovers_manifest_without_following_its_value():
    crawl = Crawl.objects.create(urls="https://example.com/")
    snapshot = Snapshot.objects.create(crawl=crawl, url="https://example.com/")
    directory = snapshot.output_dir / "title"
    directory.mkdir(parents=True)
    (directory / "title.txt").write_text("report.html")
    (snapshot.output_dir / "report.html").write_text("Unrelated file")
    result = ArchiveResult.objects.create(snapshot=snapshot, plugin="title", status="succeeded", output_str="report.html")
    assert result.update_output_metadata_from_filesystem()
    result.refresh_from_db()
    assert set(result.output_files) == {"title.txt"}
    assert result.output_size == len("report.html")
    assert result.output_str == "report.html"
    assert snapshot.resolved_title == "report.html"
    result.output_files = {}
    outputs = snapshot.discover_outputs(
        archive_results=[result],
        include_filesystem_fallback=True,
        filesystem_index={"report.html": {"size": 14}, "title/title.txt": {"size": 11}},
    )
    assert next(output["path"] for output in outputs if output["name"] == "title") == "title/title.txt"


def test_canonical_outputs_include_aliases_in_plugin_order():
    from archivebox.plugins.discovery import get_snapshot_role_names

    assert get_snapshot_role_names("thumbnail") == (
        "screenshot",
        "chrome_extension_screenshot",
        "chrome_extension_viewport",
        "iiif",
        "seo",
        "responses",
        "favicon",
    )
    assert get_snapshot_role_names("list_icon") == ("favicon",)
    assert get_snapshot_role_names("initial_preview") == (
        "singlefile",
        "chrome_extension_singlefile",
        "chrome_mhtml",
        "chrome_extension_mhtml",
        "screenshot",
        "chrome_extension_screenshot",
        "chrome_extension_viewport",
    )
