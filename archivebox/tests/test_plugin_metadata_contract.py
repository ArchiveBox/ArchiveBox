"""Declared result semantics apply to live presentation and filesystem repair."""

import pytest

from archivebox.core.models import ArchiveResult, Snapshot
from archivebox.crawls.models import Crawl

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("snapshot_output_order", True),
        ("snapshot_primary_preview", "true"),
        ("snapshot_group_order", "true"),
        ("snapshot_default_preview_order", True),
        ("snapshot_thumbnail_order", "0"),
        ("default_output_path", "../title.txt"),
        ("replay_assets", {"wacz": ["../secret"]}),
        ("archive_result_aliases", ["wget"]),
        ("archive_result_aliases", ["chrome_extension_viewport"]),
        ("snapshot_thumbnail_order", 0),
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


def test_extra_cards_accept_plain_output_metadata(snapshot):
    from archivebox.plugins.cards import matching_cards

    outputs = {"responses/index.html": {"size": 12, "mimetype": "text/html"}}
    cards = list(matching_cards(snapshot, outputs, {}, {}))
    assert [card["name"] for card in cards] == ["responses_html"]
    assert cards[0]["path"] == "responses/index.html"


def test_one_capture_can_supply_multiple_independent_cards(snapshot):
    from archivebox.plugins.cards import full_card
    from archivebox.plugins.discovery import get_plugin_catalog, snapshot_cards

    owner, types = snapshot_cards()["media"]
    assert "audio" in types and "video" in types
    assert not get_plugin_catalog()[owner].hooks
    assert not {"video", "audio", "ytdlp"} & snapshot_cards().keys()
    files = {
        "page.html": {"size": 12, "mimetype": "text/html"},
        "b.mp4": {"size": 123},
        "a.mp4": {"size": 123},
        "recording": {"size": 42, "mimetype": "audio/ogg"},
        "empty.mp4": {"size": 0},
    }
    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="responses",
        status="succeeded",
        output_str="page.html",
        output_size=300,
        output_files=files,
    )
    context = snapshot.get_html_details_context()
    cards = {card["name"]: card for card in context["snapshot_cards"]}
    assert cards["responses"]["result"] == result
    for name, path in (("media", "a.mp4"), ("responses_html", "page.html")):
        card = cards[name]
        assert card["path"] == "responses/" + path
        assert card["size"] == 0 and card["result"] is None
    assert cards["media"]["output_group"] == "embedded_media"
    selected = full_card(snapshot, "responses/b.mp4", {})
    assert selected["card"] == "media"
    assert selected["file"]["name"] == "b.mp4"
    assert [file["name"] for file in selected["files"]] == ["a.mp4", "b.mp4", "recording"]
    assert snapshot.archiveresult_set.count() == 1


@pytest.mark.parametrize(("folder", "name"), [("snapshot_list", "vidgrid"), ("cards", "media")])
def test_duplicate_template_names_fail_at_startup(initialized_archive, tmp_path, folder, name):
    import shutil
    from pathlib import Path

    from abx_plugins import get_plugins_dir
    from archivebox.tests.conftest import cli_env, run_archivebox_cmd

    (source,) = Path(get_plugins_dir()).glob(f"*/templates/{folder}/{name}")
    plugins = tmp_path / "plugins"
    destination = plugins / "copy" / "templates" / folder / name
    shutil.copytree(source, destination)
    result = run_archivebox_cmd(["shell", "-c", "print('started')"], env=cli_env(ABX_PLUGINS_DIR=str(plugins)))
    assert result.returncode != 0
    assert f"Duplicate {folder} entry" in result.stderr
    assert str(source) in result.stderr and str(destination) in result.stderr
