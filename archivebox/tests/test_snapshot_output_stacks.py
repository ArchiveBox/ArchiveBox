# ci-runner: hosted
# ci-workers: 1
# captured_page runs every plugin and caches the browser capture per process.
"""Snapshot grouping uses real stored outputs, including portable exports."""

from archivebox.tests import profile_stats, require
from typing import Any
import cProfile
import json
import shutil
import re
from pathlib import Path

import pytest
from django.contrib.auth.models import AnonymousUser
from django.template import Context
from django.test import RequestFactory

from archivebox.core.models import ArchiveResult
from archivebox.plugins.discovery import get_plugin_catalog
from archivebox.core.context_processors import get_static_cache_key
from archivebox.core.views import SnapshotView
from archivebox.config.common import ServerConfig
from archivebox.tests.conftest import ADMIN_TEST_HOST, captured_page, localhost_session, set_machine_config

pytestmark = pytest.mark.django_db
IPHONE_USER_AGENT = "Mozilla/5.0 (iPhone; CPU iPhone OS 26_0 like Mac OS X) ArchiveBoxNative/iOS"
IMAGE_FIXTURE = Path(__file__).parents[2] / "publicsite" / "assets" / "social-card.png"


def _file_pile_plugin_order(html, group=None):
    from lxml.html import fromstring

    document = fromstring(html)
    piles = document.find_class(f"files-icon-pile--{group}" if group else "files-icon-pile")
    plugins = []
    for pile in piles:
        plugins.extend(
            token.removeprefix("files-icon-plugin--")
            for node in pile.iterdescendants()
            for token in node.classes
            if token.startswith("files-icon-plugin--")
        )
        if data := pile.get("data-files-icons"):
            for member in json.loads(data):
                plugin, fragment = (member, None) if isinstance(member, str) else member
                artwork = document.get_element_by_id(f"abx-file-icon-{plugin}")
                assert artwork.tag == "template"
                fragment = fragment or artwork.get("data-fragment")
                assert fragment.startswith("#")
                plugins.append(plugin)
    return plugins


@pytest.mark.parametrize("surface", ["admin", "static", "prefetched", "public", "started"])
def test_icon_piles_match_detail_stack_priority(snapshot, client, settings, surface):
    from django.contrib.admin.sites import AdminSite
    from archivebox.core.admin_snapshots import SnapshotAdmin
    from archivebox.core.models import Snapshot
    from archivebox.tests.conftest import WEB_TEST_HOST

    for plugin in (
        "htmltotext",
        "mercury",
        "trafilatura",
        "defuddle",
        "readability",
        "singlefile",
        "archivewebpage",
        "pdf",
        "screenshot",
        "responses",
        "papersdl",
        "forumdl",
        "git",
        "headers",
    ):
        save_output(snapshot, plugin)
    save_output(snapshot, "dns", hook="10", extra_files=("first.html",))
    save_output(snapshot, "dns", hook="20", extra_files=("second.html",))
    save_output(snapshot, "git", hook="60", extra_files=("extra.html",))
    expected_groups = [
        ["archivewebpage", "singlefile"],
        ["readability", "defuddle", "mercury", "trafilatura", "htmltotext"],
        ["screenshot", "pdf"],
        ["papersdl", "git", "forumdl", "responses"],
        ["dns", "headers"],
    ]
    detail = snapshot.get_html_details_context()["archiveresults"]
    assert [item["name"] for item in detail if item["name"] != "responses_html"] == [
        plugin for group in expected_groups for plugin in group
    ]

    if surface == "admin":
        from lxml.html import fromstring

        model_admin = SnapshotAdmin(Snapshot, AdminSite())
        model_admin.request = RequestFactory().get("/admin/core/snapshot/", HTTP_HOST=ADMIN_TEST_HOST)
        setattr(model_admin.request, "archivebox_config", ServerConfig())
        rendered = str(model_admin.files(snapshot))
        article_pile = fromstring(rendered).find_class("files-icon-pile--article_text")[0]
        assert ["readability", "#readability/content.html"] in json.loads(article_pile.get("data-files-icons"))
    elif surface in {"public", "started"}:
        settings.PUBLIC_INDEX = True
        snapshot.permissions = "public"
        snapshot.status = Snapshot.StatusChoices.STARTED if surface == "started" else Snapshot.StatusChoices.SEALED
        snapshot.save()
        response = client.get("/public/", HTTP_HOST=WEB_TEST_HOST)
        assert response.status_code == 200
        rendered = response.content.decode()
    else:
        if surface == "prefetched":
            snapshot = Snapshot.objects.prefetch_related("archiveresult_set").get(pk=snapshot.pk)
        rendered = str(snapshot.icons(quote_paths=True))

    # Each group contains its cover first, then popup members in priority order.
    assert _file_pile_plugin_order(rendered) == [plugin for group in expected_groups for plugin in [group[0], *group]]


@pytest.mark.django_db(transaction=True)
def test_public_icon_pile_popover_is_created_on_hover(snapshot, live_server, browser_runtime, settings):
    from urllib.parse import urlsplit

    from playwright.sync_api import expect, sync_playwright

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}", PUBLIC_INDEX=True)
    settings.PUBLIC_INDEX = True
    snapshot.permissions = "public"
    snapshot.status = snapshot.StatusChoices.SEALED
    snapshot.save()
    for plugin in ("archivewebpage", "singlefile", "wget", "chrome_mhtml", "dom", "readability"):
        save_output(snapshot, plugin)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=[*browser_runtime["chrome_args"], "--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
        )
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.goto(f"http://web.archivebox.localhost:{port}/public/")
        pile = page.locator(".files-icon-pile--html").first
        expect(pile.locator(":scope > a")).to_have_count(1)
        expect(pile.locator(".files-icon-pile-popup")).to_have_count(0)
        cover = pile.locator(".files-icon-pile-cover")
        cover.hover()
        popup = pile.locator(".files-icon-pile-popup")
        expect(popup).to_be_visible()
        caption = popup.locator(".files-icon-pile-label")
        expect(caption).to_have_text("Web")
        assert cover.evaluate("el => getComputedStyle(el, '::after').content") == "none"
        assert not cover.evaluate("el => el.closest('[title]')?.title")
        # Rotating the full hover bridge instead of the square caret draws a stripe across the row.
        caret = popup.evaluate("el => { const {width, height} = getComputedStyle(el, '::before'); return [width, height]; }")
        assert caret == ["8px", "8px"]
        assert popup.locator("a").count() >= 5
        card = popup.bounding_box()
        for icon in popup.locator("a").all():
            box = icon.bounding_box()
            assert box is not None
            assert card is not None
            assert card["x"] <= box["x"] and box["x"] + box["width"] <= card["x"] + card["width"]
            assert card["y"] <= box["y"] and box["y"] + box["height"] <= card["y"] + card["height"]
        singlefile = popup.locator(".files-icon-plugin--singlefile")
        singlefile.hover()
        expect(popup).to_be_visible()
        expect(caption).to_have_text("Singlefile")
        assert singlefile.evaluate("el => getComputedStyle(el, '::after').content") == "none"
        expect(singlefile).to_have_accessible_name("SingleFile")
        assert "#singlefile" in require(singlefile.get_attribute("href"))
        popup.locator(".files-icon-plugin--wget").hover()
        expect(caption).to_have_text("Wget")
        caption.hover()
        expect(caption).to_have_text("Web")
        cover.focus()
        for icon in popup.locator("a").all()[:2]:
            page.keyboard.press("Tab")
            expect(icon).to_be_focused()
            expect(caption).to_have_text(require(icon.get_attribute("data-tooltip")).replace("_", " ").capitalize())
        page.keyboard.press("Shift+Tab")
        page.keyboard.press("Shift+Tab")
        expect(caption).to_have_text("Web")
        browser.close()


@pytest.mark.parametrize(
    ("security_mode", "expected_host"),
    [
        ("safe-subdomains-fullreplay", "web.archivebox.localhost"),
        ("safe-onedomain-nojsreplay", "archivebox.localhost"),
    ],
)
def test_snapshot_detail_link_stays_on_web_origin(snapshot, security_mode, expected_host):
    from archivebox.core.templatetags.core_tags import snapshot_detail_url

    config = ServerConfig(BASE_URL="http://archivebox.localhost:5797", SERVER_SECURITY_MODE=security_mode)
    url = snapshot_detail_url(Context({"CONFIG": config}), snapshot)
    assert url == f"http://{expected_host}:5797{snapshot.get_absolute_url()}"
    assert (
        snapshot_detail_url(
            Context({"STATIC_EXPORT": True, "STATIC_EXPORT_DIR": snapshot.output_dir}),
            snapshot,
        )
        == "./index.html"
    )


@pytest.mark.parametrize("username", ["admin", "accounts", "add"])
def test_snapshot_owner_matching_control_route_stays_on_web(snapshot, admin_user, client, username):
    from urllib.parse import urlsplit

    from archivebox.tests.conftest import WEB_TEST_HOST

    set_machine_config(
        BASE_URL="http://archivebox.localhost:5797",
        SERVER_SECURITY_MODE="safe-subdomains-fullreplay",
        PUBLIC_ADD_VIEW=False,
    )
    admin_user.username = username
    admin_user.save(update_fields=["username"])
    snapshot.config = {**snapshot.config, "PERMISSIONS": "public"}
    snapshot.save(update_fields=["config"])
    save_output(snapshot, "singlefile")
    path = snapshot.get_absolute_url()
    assert path.startswith(f"/{username}/")
    response = client.get(path, HTTP_HOST=WEB_TEST_HOST)
    assert response.status_code == 200
    assert b"singlefile" in response.content

    # The real control route still goes to the admin origin.
    control = client.get(f"/{username}/?next=%2F", HTTP_HOST=WEB_TEST_HOST)
    assert control.status_code == 302
    assert control["Location"] == f"http://{ADMIN_TEST_HOST}/{username}/?next=%2F"

    # Recognizing a snapshot route must not bypass snapshot permissions.
    snapshot.config = {**snapshot.config, "PERMISSIONS": "private"}
    snapshot.save(update_fields=["config"])
    denied = client.get(path, HTTP_HOST=WEB_TEST_HOST)
    assert denied.status_code == 302
    auth = urlsplit(denied["Location"])
    assert auth.netloc == ADMIN_TEST_HOST
    assert auth.path == "/admin/core/snapshot/auth/"
    login = client.get(f"{auth.path}?{auth.query}", HTTP_HOST=auth.netloc)
    assert login.status_code == 302
    assert urlsplit(login["Location"]).path == "/admin/login/"


def save_output(snapshot, plugin, filename="content.html", *, hook="50", extra_files=()):
    directory = Path(snapshot.output_dir) / plugin
    directory.mkdir(parents=True, exist_ok=True)
    for name in (filename, *extra_files):
        shutil.copyfile(captured_page(), directory / name)
    files: dict[str, dict[str, Any]] = {
        name: {"size": (directory / name).stat().st_size, "mimetype": "text/html"} for name in (filename, *extra_files)
    }
    return ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin=plugin,
        hook_name=f"on_Snapshot__{hook}_{plugin}.py",
        status=ArchiveResult.StatusChoices.SUCCEEDED,
        output_str=filename,
        output_files=files,
        output_size=sum(file["size"] for file in files.values()),
    )


def save_response_image(snapshot, filename="all/example.png"):
    path = Path(snapshot.output_dir) / "responses" / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(IMAGE_FIXTURE, path)
    return ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="responses",
        hook_name="on_Snapshot__24_responses.daemon.bg.js",
        status=ArchiveResult.StatusChoices.SUCCEEDED,
        output_str=filename,
        output_files={
            filename: {
                "size": path.stat().st_size,
                "mimetype": "image/png",
                "extension": "png",
            },
        },
        output_size=path.stat().st_size,
    )


@pytest.mark.parametrize("discover_files", [False, True])
def test_detail_render_normalizes_each_result_once_without_stale_reruns(snapshot, discover_files):
    from django.template.loader import render_to_string

    results = [
        save_output(snapshot, plugin, extra_files=tuple(f"asset-{index}.html" for index in range(64)))
        for plugin in ("singlefile", "readability", "git")
    ]
    request = RequestFactory().get(f"/{snapshot.url_path}/index.html", HTTP_HOST=ADMIN_TEST_HOST)
    request.user = AnonymousUser()
    profile = cProfile.Profile()
    with profile:
        context = snapshot.get_html_details_context(request=request, discover_files=discover_files)
        html = render_to_string("core/snapshot_output_cards.html", context, request=request)
    assert {output["name"] for output in context["archiveresults"]} == {result.plugin for result in results}
    assert (context["num_outputs"], context["num_failures"]) == (3, 0)
    for result in results:
        assert f'data-plugin-name="{result.plugin}"' in html
        output = next(output for output in context["archiveresults"] if output["name"] == result.plugin)
        assert output["result_ids"] == str(result.id)
        assert output["size"] == result.output_size
        assert output["path"] == f"{result.plugin}/content.html"
    normalizations = sum(
        values[1]
        for (filename, _line, function), values in profile_stats(profile).items()
        if filename.endswith("core/models.py") and function == "_normalize_output_files"
    )
    # WHY: grouping, sizes, folder links and cards share the same read-only
    # result rows. Revalidating every saved file for each consumer stalls snapshot.
    assert normalizations == len(results), normalizations
    path_resolutions = sum(
        values[1]
        for (filename, _line, function), values in profile_stats(profile).items()
        if filename.endswith("core/models.py") and function == "embed_path_db"
    )
    assert path_resolutions == len(results), "Folder links must reuse the output path already selected for each card"

    # Rendering must not cache runner-owned rows or carry a manifest into the
    # next render: an ordinary rerun can replace metadata and status meanwhile.
    result = results[0]
    assert "content.html" in result.output_file_map()
    replacement = Path(snapshot.output_dir) / result.plugin / "replacement.html"
    replacement.write_text("<h1>New captured output</h1>")
    result.output_str = "replacement.html"
    result.output_files = {"replacement.html": {"size": replacement.stat().st_size, "mimetype": "text/html"}}
    result.output_size = replacement.stat().st_size
    result.save()
    assert set(result.output_file_map()) == {"replacement.html"}
    updated = snapshot.get_html_details_context(request=request, discover_files=discover_files)
    output = next(output for output in updated["archiveresults"] if output["name"] == result.plugin)
    assert output["path"] == f"{result.plugin}/replacement.html"
    assert output["size"] == replacement.stat().st_size
    assert (replacement.parent / "content.html").exists()
    result.status = ArchiveResult.StatusChoices.FAILED
    result.save(update_fields=["status"])
    final = snapshot.get_html_details_context(request=request, discover_files=discover_files)
    assert (final["num_outputs"], final["num_failures"]) == (2, 1)
    assert (snapshot.num_outputs, snapshot.num_failures) == (2, 1)
    assert result.plugin not in {output["name"] for output in final["archiveresults"]}
    assert replacement.read_text() == "<h1>New captured output</h1>"


def test_snapshot_groups_prefer_requested_plugins_and_keep_unclassified_outputs(snapshot):
    for plugin in (
        "dom",
        "singlefile",
        "wget",
        "mercury",
        "htmltotext",
        "defuddle",
        "readability",
        "liteparse",
        "trafilatura",
        "opendataloader",
        "papersdl",
        "custom_output",
        "archivewebpage",
        "chrome_mhtml",
        "responses",
        "pdf",
        "screenshot",
    ):
        save_output(snapshot, plugin)

    context = snapshot.get_html_details_context()
    groups = {group["id"]: group for group in context["output_groups"]}
    assert list(groups) == ["html", "article_text", "images", "embedded_media", "metadata", "other"]
    assert [group["label"] for group in groups.values()] == ["Web", "Article text", "Images", "Embedded media", "Metadata", "Other files"]
    outputs = context["archiveresults"]

    def names(group):
        return [output["name"] for output in outputs if output["output_group"] == group]

    assert names("html") == ["archivewebpage", "singlefile", "chrome_mhtml", "wget", "dom", "responses_html"]

    catalog = get_plugin_catalog()
    assert [output["display_name"] for output in outputs if output["output_group"] == "html"] == [
        catalog[name].config.title for name in names("html")
    ]
    for output in outputs:
        if output["name"] in catalog:
            assert output["display_name"] == catalog[output["name"]].config.title
    assert names("images") == ["screenshot", "pdf", "liteparse"]
    assert names("article_text") == ["readability", "defuddle", "mercury", "trafilatura", "htmltotext", "opendataloader"]
    assert "liteparse" not in names("embedded_media")
    assert "papersdl" in names("embedded_media")
    assert names("other") == ["custom_output"]
    assert context["best_result"]["name"] == "singlefile"


@pytest.mark.parametrize(
    ("plugin", "server_plugin", "filename", "mimetype", "group"),
    [
        ("chrome_extension_viewport", "screenshot", "screenshot.png", "image/png", "images"),
        ("chrome_extension_screenshot", "screenshot", "screenshot.png", "image/png", "images"),
        ("chrome_extension_singlefile", "singlefile", "singlefile.html", "text/html", "html"),
    ],
)
def test_extension_uploads_share_stacks_without_sharing_files(
    snapshot,
    client,
    api_headers,
    plugin,
    server_plugin,
    filename,
    mimetype,
    group,
):
    from django.core.files.uploadedfile import SimpleUploadedFile
    from django.template.loader import render_to_string
    from archivebox.core.routes_util import get_snapshot_host

    image = mimetype == "image/png"
    server_bytes = (IMAGE_FIXTURE if image else captured_page()).read_bytes()
    extension_bytes = (IMAGE_FIXTURE.parents[1] / "icon.png" if image else IMAGE_FIXTURE.parents[1] / "index.html").read_bytes()
    assert server_bytes != extension_bytes
    server_path = Path(snapshot.output_dir) / server_plugin / filename
    server_path.parent.mkdir(parents=True, exist_ok=True)
    server_path.write_bytes(server_bytes)
    server_result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin=server_plugin,
        hook_name=f"on_Snapshot__50_{server_plugin}.js",
        status=ArchiveResult.StatusChoices.SUCCEEDED,
        output_str=filename,
        output_files={filename: {"size": len(server_bytes), "mimetype": mimetype}},
    )
    response = client.post(
        "/api/v1/core/archiveresults",
        {
            "snapshot_id": str(snapshot.id),
            "plugin": plugin,
            "files": SimpleUploadedFile(filename, extension_bytes, content_type=mimetype),
        },
        **api_headers,
    )
    assert response.status_code == 200, response.content
    uploaded = ArchiveResult.objects.get(pk=response.json()["id"])
    assert uploaded.plugin == plugin
    assert uploaded.id != server_result.id
    assert server_path.read_bytes() == server_bytes
    assert (Path(snapshot.output_dir) / plugin / filename).read_bytes() == extension_bytes

    context = snapshot.get_html_details_context()
    outputs = {output["name"]: output for output in context["archiveresults"]}
    assert outputs[plugin]["output_group"] == group
    assert outputs[server_plugin]["output_group"] == group
    html = render_to_string("core/snapshot_output_cards.html", context)
    cards = re.findall(r'<div class="thumb-card[^>]*>', html)
    for name in (server_plugin, plugin):
        matching = [card for card in cards if f'data-output-path="{name}/{filename}"' in card]
        assert len(matching) == 1
        assert f'data-output-group="{group}"' in matching[0]

    client.force_login(snapshot.crawl.created_by)
    host = get_snapshot_host(str(snapshot.id))
    for name, expected in ((server_plugin, server_bytes), (plugin, extension_bytes)):
        raw = client.get(f"/{name}/{filename}?raw=1", HTTP_HOST=host)
        assert raw.status_code == 200
        body = b"".join(raw.streaming_content) if raw.streaming else raw.content
        assert body == expected


@pytest.mark.parametrize("larger_plugin", ["responses", "papersdl"])
def test_papersdl_is_above_responses_regardless_of_output_size(snapshot, larger_plugin):
    for plugin in ("responses", "papersdl"):
        save_output(snapshot, plugin, extra_files=("extra.html",) if plugin == larger_plugin else ())

    outputs = snapshot.get_html_details_context()["archiveresults"]
    media = [output for output in outputs if output["output_group"] == "embedded_media"]
    assert next(output for output in media if output["name"] == larger_plugin)["size"] == 2 * captured_page().stat().st_size
    assert [output["name"] for output in media] == ["papersdl", "responses"]


def test_equal_outputs_sort_by_whole_output_size_without_double_counting_hooks(snapshot):
    save_output(snapshot, "git", extra_files=("README.html", "license.html"))
    save_output(snapshot, "forumdl")
    save_output(snapshot, "gallerydl")
    first_dns = save_output(snapshot, "dns", extra_files=("second.html",))
    save_output(snapshot, "headers")
    # Two hooks report an overlapping path. The second also captures another file.
    second_dns = save_output(snapshot, "dns", hook="60", extra_files=("third.html",))
    context = snapshot.get_html_details_context()
    outputs = context["archiveresults"]
    assert [output["name"] for output in outputs if output["output_group"] == "embedded_media"] == ["git", "forumdl", "gallerydl"]
    metadata = [output for output in outputs if output["output_group"] == "metadata"]
    assert [output["name"] for output in metadata] == ["dns", "headers"]
    # Both hooks retain the shared path, but the plugin owns only three files.
    assert set(first_dns.output_file_map()) & set(second_dns.output_file_map())
    assert metadata[0]["size"] == 3 * captured_page().stat().st_size
    assert len(metadata[0]["result_ids"].split(",")) == 2


def test_changelist_files_sort_unranked_outputs_using_all_sibling_manifests(snapshot, admin_client):
    save_output(snapshot, "extra_beta", extra_files=("first.html",))
    failed = save_output(snapshot, "extra_beta", hook="60", extra_files=("second.html",))
    failed.status = ArchiveResult.StatusChoices.FAILED
    failed.output_size = 0
    failed.save(update_fields=["status", "output_size"])
    save_output(snapshot, "extra_alpha", extra_files=("first.html",))
    save_output(snapshot, "extra_zulu", extra_files=("first.html", "second.html", "third.html"))
    save_output(snapshot, "archivedotorg")

    response = admin_client.get("/admin/core/snapshot/", HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    # The retained files from both hooks put beta between four-file zulu and
    # two-file alpha. The shared content.html counts only once.
    assert _file_pile_plugin_order(response.content, "other") == [
        "extra_zulu",
        "extra_zulu",
        "extra_beta",
        "extra_alpha",
    ]
    assert b'id="abx-file-icon-archivedotorg"' not in response.content


@pytest.mark.parametrize("static_export", [False, True])
@pytest.mark.parametrize(
    ("filename", "root_relative", "expected_folder"),
    [
        ("capture.html", False, "singlefile"),
        ("nested/capture.html", False, "singlefile"),
        ("capture.html", True, ""),
        ("legacy/capture.html", True, "legacy"),
    ],
)
def test_detail_folder_links_reuse_selected_output_path(snapshot, filename, root_relative, expected_folder, static_export):
    relative_path = filename if root_relative else f"singlefile/{filename}"
    path = snapshot.output_dir / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("<h1>Saved capture</h1>")
    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="singlefile",
        status=ArchiveResult.StatusChoices.SUCCEEDED,
        output_str=filename,
        output_files={filename: {"size": path.stat().st_size, "root_relative": root_relative}},
        output_size=path.stat().st_size,
    )
    context = snapshot.get_html_details_context(static_export_dir=snapshot.output_dir if static_export else None)
    output = next(output for output in context["archiveresults"] if output["result"] == result)
    assert output["path"] == relative_path
    assert output["folder_path"] == expected_folder


def test_static_export_uses_captured_pages_and_file_viewers(tmp_path, browser_runtime):
    from lxml.html import fromstring
    from playwright.sync_api import expect, sync_playwright

    from archivebox.tests.conftest import run_archivebox_cmd

    # Export the same complete CLI capture used by the stack tests. Each
    # producer chooses its own filename and records its own output manifest.
    original = captured_page()
    collection = next(folder for folder in original.parents if (folder / "index.sqlite3").is_file())
    destination = tmp_path / "offline"
    result = run_archivebox_cmd(
        ["manage", "site_export", "--format", "html", "--query", "", "--destination", str(destination)],
        input="y\n",
        cwd=collection,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    record = json.loads((destination / "index.jsonl").read_text())
    details = destination / record["archive_path"] / "index.html"
    cards = fromstring(details.read_text())
    url = record["url"]
    links = (destination / "archivebox-links.js").read_text()
    assert f"{url.removeprefix('http:')}index.html" in links
    assert b"archivebox-links.js" in (destination / f"pages/{record['id']}/dom/output.html").read_bytes()
    assert (details.parent / original.relative_to(original.parents[2])).read_bytes() == original.read_bytes()
    (player,) = cards.xpath('//*[@data-plugin-name="archivewebpage"]/@data-preview-url')
    replay = (details.parent / player).read_text()
    assert f'data-url="{url}"' in replay
    assert "const index = {};" not in replay

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(offline=True)
        page.goto(details.as_uri() + "#readability/content.html")
        files = page.frame_locator("#main-frame")
        expect(files.get_by_role("button", name="Article", exact=True)).to_have_attribute("aria-pressed", "true")
        files.get_by_role("button", name="Source", exact=True).click()
        expect(files.frame_locator('iframe[name="file-preview"]').locator("pre").first).to_contain_text("tide table")
        page.goto(details.as_uri() + "#htmltotext/htmltotext.txt")
        expect(files.get_by_role("button", name="Full card", exact=True)).to_have_attribute("aria-pressed", "true")
        expect(files.frame_locator('iframe[name="file-preview"]').get_by_role("article")).to_contain_text("tide table")
        browser.close()


def test_stacks_render_live_and_static_without_losing_output_actions(snapshot, admin_user):
    from lxml.html import fromstring

    save_output(snapshot, "liteparse")
    liteparse = get_plugin_catalog()["liteparse"].config.title
    result = save_output(snapshot, "defuddle")
    request = RequestFactory().get(f"/{snapshot.url_path}/index.html", HTTP_HOST=ADMIN_TEST_HOST)
    request.user = admin_user
    response = SnapshotView.render_live_index(request, snapshot)
    assert response.status_code == 200
    live_html = response.content.decode()
    assert 'data-output-group="article_text"' in live_html
    assert 'id="snapshot-output-groups"' in live_html
    assert f'data-archive-result-ids="{result.id}"' in live_html
    assert 'title="Download output file"' in live_html
    assert 'title="Open output folder"' in live_html
    assert 'title="Delete this output"' in live_html
    assert 'title="Browse the full SNAP_DIR for this snapshot"' not in live_html
    assert "See all files..." not in live_html
    assert 'aria-label="Search Archive.org"' in live_html

    request.user = AnonymousUser()
    assert 'title="Delete this output"' not in SnapshotView.render_live_index(request, snapshot).content.decode()

    snapshot.write_html_details()
    exported = (Path(snapshot.output_dir) / "index.html").read_text()
    assert 'data-output-group="article_text"' in exported
    assert 'href="./defuddle/content.html"' in exported
    for html in (live_html, exported):
        assert 'data-plugin-name="liteparse"' in html
        (label,) = fromstring(html).xpath('//*[@data-plugin-name="liteparse"]//h2/span[@class="card-title-label"]')
        assert label.xpath('./span[@class="card-title-text"]/text()') == [liteparse] == ["Liteparse OCR"]
        for card in fromstring(html).xpath("//*[@data-plugin-name]"):
            title = get_plugin_catalog()[card.get("data-plugin-name")].config.title
            assert card.get("data-display-name") == title
            assert card.xpath('.//span[@class="card-title-text"]/text()') == [title]
        assert label.xpath('./span[@class="card-title-icon"]/img[starts-with(@src, "data:image/svg+xml;base64,")]')
        assert not label.xpath(".//svg")
    assert 'title="Delete this output"' not in exported
    assert "initializeOutputStacks" in exported
    assert "localhost" not in exported


def test_filesystem_fallback_uses_directory_size_for_equal_outputs(snapshot):
    for plugin, count in (("gallerydl", 1), ("git", 3)):
        directory = Path(snapshot.output_dir) / plugin
        directory.mkdir(parents=True)
        for index in range(count):
            shutil.copyfile(captured_page(), directory / f"page-{index}.html")
    context = snapshot.get_html_details_context(static_export_dir=Path(snapshot.output_dir))
    media = [output for output in context["archiveresults"] if output["output_group"] == "embedded_media"]
    assert [output["name"] for output in media] == ["git", "gallerydl"]
    assert media[0]["size"] == 3 * captured_page().stat().st_size


def test_shared_image_card_opens_the_file_and_preserves_the_responses_gallery(snapshot):
    from urllib.parse import parse_qs, urlsplit
    from lxml.html import fromstring

    image = snapshot.output_dir / "responses/all/photo.png"
    image.parent.mkdir(parents=True)
    shutil.copyfile(IMAGE_FIXTURE, image)
    for plugin, path in (("responses", "all/photo.png"), ("staticfile", "responses/all/photo.png")):
        ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin=plugin,
            status=ArchiveResult.StatusChoices.SUCCEEDED,
            output_str=path,
            output_files={path: {"size": image.stat().st_size, "mimetype": "image/png", "root_relative": plugin == "staticfile"}},
            output_size=image.stat().st_size,
        )
    request = RequestFactory().get(f"/{snapshot.url_path}/index.html", HTTP_HOST=ADMIN_TEST_HOST)
    request.user = AnonymousUser()
    page = fromstring(SnapshotView.render_live_index(request, snapshot).content)
    urls = {
        card.get("data-plugin-name"): urlsplit(card.get("data-preview-url"))
        for card in page.xpath("//*[@data-plugin-name and @data-preview-url]")
    }
    assert urls["staticfile"].path == urls["responses"].path
    assert parse_qs(urls["staticfile"].query)["raw"] == ["1"]
    assert "raw" not in parse_qs(urls["responses"].query)
    assert parse_qs(urls["responses"].query)["preview"] == ["1"]


def test_responses_html_card_requires_saved_html_and_keeps_gallery(snapshot):
    from lxml.html import fromstring

    result = save_output(snapshot, "responses")
    outputs = snapshot.get_html_details_context()["archiveresults"]
    cards = {output["name"]: output for output in outputs}
    assert cards["responses"]["output_group"] == "embedded_media"
    assert cards["responses_html"]["output_group"] == "html"
    assert cards["responses_html"]["path"] == "responses/content.html"
    assert cards["responses_html"]["result"] == result
    assert cards["responses_html"]["result_ids"] == ""
    assert len(outputs) == len(cards) == 2
    assert sum(output["size"] for output in outputs) == result.output_size
    request = RequestFactory().get(f"/{snapshot.url_path}/index.html", HTTP_HOST=ADMIN_TEST_HOST)
    request.user = AnonymousUser()
    from django.template.loader import render_to_string

    html = render_to_string("core/snapshot_output_cards.html", snapshot.get_html_details_context(request=request), request=request)
    assert 'data-plugin-name="responses_html"' in html
    assert "responses/content.html?card=responses_html" in html
    assert "responses/content.html?preview=1" in html
    card = fromstring(html).xpath('//*[@data-plugin-name="responses_html"]')[0]
    (frame,) = card.xpath(".//iframe")
    assert f"/_card/{result.pk}?card=responses_html&" in frame.get("src")
    assert frame.get("sandbox") == "allow-scripts allow-same-origin"
    assert "/responses/content.html?card=responses_html&" in card.get("data-preview-url")
    (Path(snapshot.output_dir) / "responses" / "data.json").write_text("{}")
    result.output_str = "data.json"
    result.output_files = {"data.json": {"size": 2, "mimetype": "application/json"}}
    result.save()
    assert "responses_html" not in {output["name"] for output in snapshot.get_html_details_context()["archiveresults"]}


@pytest.mark.django_db(transaction=True)
def test_responses_html_thumbnail_is_passive_until_selected(snapshot, live_server, browser_runtime):
    from urllib.parse import urlsplit
    from playwright.sync_api import expect, sync_playwright

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    save_output(snapshot, "responses")
    # The responses hook creates the gallery directory before collecting
    # any subresources, even when the only saved file is the main document.
    (Path(snapshot.output_dir) / "responses" / "all").mkdir()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=[*browser_runtime["chrome_args"], "--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
        )
        page = browser.new_page()
        messages = []
        page.on("console", lambda msg: messages.append(msg.text))
        shell = f"http://web.archivebox.localhost:{port}{snapshot.get_absolute_url()}/index.html#responses/content.html"
        page.goto(shell)
        main = page.frame_locator("#main-frame")
        card = page.locator('.output-stack-html iframe[title="Responses HTML card"]')
        expect(card.content_frame.frame_locator("iframe").locator("h1")).to_have_text("Reading a tide table")
        expect(main.locator("pre.archivebox-text-preview")).to_have_text(captured_page().read_text())
        assert "tide-table-loaded" not in messages
        page.get_by_role("link", name="Preview Responses HTML", exact=True).click(timeout=5000)
        expect(page.locator("#main-frame").content_frame.locator("h1")).to_have_text("Reading a tide table")
        assert messages.count("tide-table-loaded") == 1
        # The gallery must retain its own address after a click and reload.
        page.locator(".output-stack-embedded_media").click()
        expect(page).to_have_url(shell + "?preview=1")
        expect(main.locator("#gallery")).to_be_attached()
        expect(main.get_by_role("button", name="Icon grid")).to_have_attribute("aria-pressed", "true")
        page.reload()
        expect(main.locator("#gallery")).to_be_attached()
        expect(main.get_by_role("button", name="Icon grid")).to_have_attribute("aria-pressed", "true")
        assert messages.count("tide-table-loaded") == 1
        browser.close()


@pytest.mark.parametrize(
    ("security_mode", "expected_host"),
    (
        ("safe-onedomain-nojsreplay", "archivebox.localhost:8937"),
        ("safe-subdomains-fullreplay", "snap-{snapshot_suffix}.archivebox.localhost:8937"),
    ),
)
def test_responses_card_uses_snapshot_origin_for_nested_preview_urls(snapshot, security_mode, expected_host):
    from archivebox.core.templatetags.core_tags import plugin_card

    result = save_response_image(snapshot)
    request = RequestFactory().get(
        f"/{snapshot.url_path}/index.html",
        secure=True,
        HTTP_HOST="archivebox.localhost:8937",
    )
    config = ServerConfig(BASE_URL="https://archivebox.localhost:8937", SERVER_SECURITY_MODE=security_mode)
    html = plugin_card(Context({"request": request, "CONFIG": config}), result)
    expected_host = expected_host.format(snapshot_suffix=str(snapshot.id)[-12:])
    assert f"https://{expected_host}/" in html
    assert f"_card/{result.id}" in html
    assert "/responses/all/example.png?raw=1" not in html


def test_responses_card_uses_relative_preview_urls_in_static_export(snapshot):
    from archivebox.core.templatetags.core_tags import plugin_card

    result = save_response_image(snapshot)
    html = plugin_card(
        Context({"STATIC_EXPORT": True, "STATIC_EXPORT_DIR": snapshot.output_dir}),
        result,
    )
    assert 'src="./responses/all/example.png?raw=1"' in html
    assert "localhost" not in html


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "tag_names",
    [
        ("daily", "hacker-news"),
        ("daily", "hacker-news", ("a very long tag name " * 4).strip(), "linux", "hardware", "computers"),
        (
            "daily",
            "hacker-news",
            "linux",
            "hardware",
            "computers",
            "technology",
            "bookmarks",
            "research",
            "open-source",
            "programming",
            "tutorials",
            "reference",
        ),
    ],
)
@pytest.mark.parametrize("long_url", [False, True])
def test_snapshot_header_tags_overflow_without_hiding_url(snapshot, live_server, browser_runtime, tag_names, tmp_path, long_url):
    from urllib.parse import urlsplit
    from playwright.sync_api import sync_playwright
    from archivebox.core.models import Tag

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    snapshot.permissions = "public"
    snapshot.title = "An inexpensive computer running Linux and BusyBox with a very long descriptive title " * 3
    if long_url:
        snapshot.url = "https://www.iana.org/assignments/ospf-authentication-codes/ospf-authentication-codes.xhtml#authentication-codes"
    snapshot.save(update_fields=["permissions", "title", "url"])
    snapshot.tags.set([Tag.objects.create(name=name) for name in tag_names])
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=browser_runtime["chrome_args"],
        )
        page = browser.new_page()
        page.goto(f"http://web.archivebox.localhost:{port}{snapshot.get_absolute_url()}/index.html")
        for width in (1920, 1440, 1280, 1100, 768, 600, 390, 320):
            page.set_viewport_size({"width": width, "height": 900})
            page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
            summary = page.locator(".header-tags > summary")
            bounds = summary.bounding_box()
            pills = summary.locator(".tag-pill:visible")
            more = summary.locator(".header-tags-more")
            assert bounds is not None
            assert bounds["height"] == 20
            for pill in pills.all():
                box = pill.bounding_box()
                assert box is not None
                assert box["x"] >= bounds["x"] - 1
                assert box["x"] + box["width"] <= bounds["x"] + bounds["width"] + 1
                assert box["y"] == bounds["y"]
            visible_items = summary.locator(".tag-pill:visible, .header-tags-more:visible")
            last = visible_items.last.bounding_box()
            assert last is not None
            assert abs(last["x"] + last["width"] - bounds["x"] - bounds["width"]) <= 1
            if width >= 768:
                assert summary.evaluate("el => el.clientWidth <= el.closest('.header-page-metadata').clientWidth * 0.4 + 1")
            if len(tag_names) == 2 and width >= 768:
                assert pills.count() == 2
            if pills.count() < len(tag_names):
                assert more.inner_text() == f"+{len(tag_names) - pills.count()}"
                assert more.is_visible()
            url = page.locator(".header-url-text")
            if long_url:
                assert require(url.bounding_box())["width"] >= 120
                if width >= 768:
                    # Long metadata must retain its share instead of being
                    # squeezed out by the URL's newly reclaimed spare space.
                    metadata = page.locator(".header-page-metadata").bounding_box()
                    assert metadata is not None
                    assert abs(require(url.bounding_box())["width"] / metadata["width"] - 9 / 11) < 0.01
            else:
                assert url.evaluate("el => el.scrollWidth <= el.clientWidth")
            page.locator(".header-top").screenshot(path=str(tmp_path / f"header-{width}.png"))
            height = require(page.locator(".header-top").bounding_box())["height"]
            summary.click()
            menu = page.locator(".header-tags .snapshot-variants-list")
            assert menu.is_visible()
            assert sorted(menu.locator(".tag-pill").all_text_contents()) == sorted(tag_names)
            assert require(page.locator(".header-top").bounding_box())["height"] == height
            if width == 1440:
                page.screenshot(path=str(tmp_path / "tags-menu-1440.png"))
            summary.click()
        browser.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("native_app", [False, True])
def test_snapshot_header_url_uses_space_left_by_short_metadata(snapshot, live_server, browser_runtime, tmp_path, native_app):
    from urllib.parse import urlsplit

    from playwright.sync_api import sync_playwright

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    snapshot.permissions = "public"
    snapshot.title = "Spacecraft - NASA Science"
    snapshot.url = "https://science.nasa.gov/mission/voyager/spacecraft/"
    snapshot.save(update_fields=["permissions", "title", "url"])
    snapshot.save_tags(["pdf-link-rule"])

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=browser_runtime["chrome_args"],
        )
        page = browser.new_page(
            user_agent="Mozilla/5.0 (iPad; CPU OS 26_0 like Mac OS X) ArchiveBoxNative/iOS" if native_app else None,
        )
        page.goto(f"http://web.archivebox.localhost:{port}{snapshot.get_absolute_url()}/index.html")
        for width in (1062, 1280, 1920):
            page.set_viewport_size({"width": width, "height": 900})
            page.evaluate("() => document.fonts.ready.then(() => new Promise(requestAnimationFrame))")
            actions = require(page.locator(".header-url-actions").bounding_box())
            captures = require(page.locator(".header-capture-row").bounding_box())
            assert abs(actions["y"] - require(page.locator(".header-url-location").bounding_box())["y"]) <= 1
            assert abs(actions["y"] - captures["y"]) <= 1
            assert actions["x"] + actions["width"] <= captures["x"]
            url = page.locator(".header-url-text")
            title = page.locator(".header-title-text")
            tag = page.locator(".header-tags > summary")
            page.locator(".header-top").screenshot(path=str(tmp_path / f"short-metadata-{width}.png"))
            assert url.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
            assert title.evaluate("""el => {
                const text = document.createRange();
                text.selectNodeContents(el);
                return text.getBoundingClientRect().width <= el.getBoundingClientRect().width;
            }""")
            assert abs(require(url.bounding_box())["y"] - require(title.bounding_box())["y"]) < 5
            assert require(title.bounding_box())["x"] + require(title.bounding_box())["width"] <= require(tag.bounding_box())["x"]
        browser.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("native_app", [False, True])
def test_mobile_snapshot_header_fits_short_title_tags_and_keeps_output_toggle_separate(snapshot, live_server, browser_runtime, native_app):
    from urllib.parse import urlsplit
    from playwright.sync_api import expect, sync_playwright
    from archivebox.core.models import Tag

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    snapshot.permissions = "public"
    snapshot.title = "Download"
    snapshot.url = "https://example.com/OpenWebTextCorpus"
    snapshot.save(update_fields=["permissions", "title", "url"])
    tags = ("dataset-curation", "deduplication", "documents", "language", "modeling", "nlp", "openwebtext", "training")
    snapshot.tags.set([Tag.objects.create(name=name) for name in tags])

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=browser_runtime["chrome_args"],
        )
        # Let the embed script install the real Back control and all its
        # layout classes together, just as it does in the phone WebView.
        page = browser.new_page(
            viewport={"width": 1062, "height": 844},
            user_agent=IPHONE_USER_AGENT if native_app else None,
        )
        page.goto(f"http://web.archivebox.localhost:{port}{snapshot.get_absolute_url()}/index.html", wait_until="domcontentloaded")
        summary = page.locator(".header-tags > summary")
        pills = summary.locator(".tag-pill:visible")
        expect(pills.nth(2)).to_be_visible()
        assert page.locator(".header-title-text").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        assert page.locator(".header-url-text").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        counter = summary.locator(".header-tags-more")
        page.set_viewport_size({"width": 2200, "height": 844})
        expect(pills).to_have_count(len(tags))
        expect(counter).to_be_hidden()
        page.set_viewport_size({"width": 440, "height": 844})
        page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        expect(pills.nth(2)).to_be_visible()
        assert all(pill.evaluate("el => el.scrollWidth <= el.clientWidth + 1") for pill in pills.all())
        expect(counter).to_have_text(f"+{len(tags) - pills.count()}")
        assert counter.is_visible()
        logo = page.locator(".header-archivebox img")
        expect(logo).to_be_visible()
        assert logo.evaluate("async el => { await el.decode(); return el.naturalWidth > 0 }")
        if native_app:
            expect(page.locator(".header-archivebox")).to_have_attribute("href", "archivebox://back")

        toggle = page.get_by_role("button", name="Toggle saved outputs")
        assert toggle.evaluate("el => getComputedStyle(el).position") == "static"
        box = toggle.bounding_box()
        assert box is not None
        assert box["width"] >= 32 and box["height"] >= 44 and box["x"] + box["width"] <= 440
        count_box = counter.bounding_box()
        assert count_box is not None
        assert count_box["x"] + count_box["width"] <= box["x"]
        for selector in (".header-url-text", ".header-capture-row"):
            bounds = page.locator(selector).bounding_box()
            if bounds:
                assert bounds["x"] + bounds["width"] <= box["x"]

        tray = page.locator("#snapshot-output-browser")
        expect(tray).to_be_visible()
        summary.click()
        menu = page.locator(".header-tags .snapshot-variants-list")
        expect(menu).to_be_visible()
        assert sorted(menu.locator(".tag-pill").all_text_contents()) == sorted(tags)
        expect(tray).to_be_visible()
        summary.click()
        toggle.click()
        expect(toggle).to_have_attribute("aria-expanded", "false")
        expect(tray).to_be_hidden()
        toggle.click()
        expect(toggle).to_have_attribute("aria-expanded", "true")
        expect(tray).to_be_visible()
        page.set_viewport_size({"width": 320, "height": 844})
        summary.click()
        expect(menu).to_be_visible()
        menu_box = menu.bounding_box()
        assert menu_box is not None
        assert menu_box["x"] >= 0 and menu_box["x"] + menu_box["width"] <= 320
        browser.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("javascript", [False, True])
def test_responses_card_paints_only_largest_nine_tiles_in_three_by_three_grid(snapshot, live_server, browser_runtime, javascript):
    import base64
    import hashlib
    import json
    from urllib.parse import urlsplit
    from uuid import uuid4

    from playwright.sync_api import sync_playwright

    from archivebox.core.routes_util import get_snapshot_host

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}", SERVER_SECURITY_MODE="safe-subdomains-fullreplay")
    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    host = get_snapshot_host(str(snapshot.id)).split(":")[0]
    responses_dir = Path(snapshot.output_dir) / "responses"
    (responses_dir / "all").mkdir(parents=True)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=[f"--host-resolver-rules=MAP {host} 127.0.0.1"],
        )
        # The grid needs real PNG bytes, not a compositor frame for every fixture image.
        renderer = browser.new_page()
        png_images = renderer.evaluate(
            """() => Array.from({length: 24}, (_, number) => {
                const canvas = document.createElement("canvas");
                canvas.width = 40 + number * 12;
                canvas.height = 30 + number * 8;
                const ctx = canvas.getContext("2d");
                ctx.fillStyle = `hsl(${number * 15} 70% 50%)`;
                ctx.fillRect(0, 0, canvas.width, canvas.height);
                ctx.fillStyle = "black";
                ctx.font = "bold 32px serif";
                ctx.textBaseline = "top";
                ctx.fillText(String(number), 0, 0);
                return canvas.toDataURL("image/png").split(",")[1];
            })""",
        )
        output_files, index = {}, []
        for number, png_image in enumerate(png_images):
            body = base64.b64decode(png_image)
            name = f"all/20261012T1247{number:02d}__GET__{uuid4()}__https_3A_2F_2Fexample.com_2Fimage-{number}.png"
            (responses_dir / name).write_bytes(body)
            output_files[name] = {"size": len(body), "mimetype": "image/png", "extension": "png"}
            index.append(
                {
                    "url": f"https://example.com/image-{number}.png",
                    "responseSha256": hashlib.sha256(body).hexdigest(),
                    "mimeType": "image/png",
                    "path": f"./{name}",
                },
            )
        font_name = "all/20261012T124800__GET__svg-font.svg"
        font_body = (
            b'<svg xmlns="http://www.w3.org/2000/svg"><defs><font id="icons">'
            b'<font-face font-family="Icons"/><glyph unicode="A" d="M0 0"/>'
            b"</font></defs></svg>" + b" " * 16384
        )
        (responses_dir / font_name).write_bytes(font_body)
        output_files[font_name] = {
            "size": len(font_body),
            "mimetype": "image/svg+xml",
            "extension": "svg",
        }
        index.append(
            {
                "url": "https://example.com/icons.svg",
                "responseSha256": hashlib.sha256(font_body).hexdigest(),
                "mimeType": "image/svg+xml",
                "resourceType": "Font",
                "path": f"./{font_name}",
            },
        )
        browser.close()
    (responses_dir / "index.jsonl").write_text("".join(json.dumps(entry) + "\n" for entry in index))
    output_files["index.jsonl"] = {"size": (responses_dir / "index.jsonl").stat().st_size, "mimetype": "application/x-ndjson"}
    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="responses",
        hook_name="on_Snapshot__24_responses.daemon.bg.js",
        status=ArchiveResult.StatusChoices.SUCCEEDED,
        output_str="responses/index.jsonl",
        output_files=output_files,
    )
    by_size = sorted((name for name in output_files if name.startswith("all/")), key=lambda name: -output_files[name]["size"])
    # LiteParse parsed only the two smallest images, as it does on real pages
    # where it OCRs a few of many captures. Its sources lead the grid and the
    # largest remaining captures fill the other seven tiles.
    parsed = by_size[-2:]
    liteparse_dir = Path(snapshot.output_dir) / "liteparse"
    liteparse_dir.mkdir()
    liteparse_files = {}
    for name in parsed:
        # LiteParse names outputs after the sanitized source basename capped
        # at 96 chars, and records the full source name in a header comment.
        output_name = re.sub(r"[^A-Za-z0-9._-]+", "-", Path(name).name).strip("-")[:96] + ".txt"
        text = f"<!-- source: {Path(name).name} -->\nOCR text from {Path(name).name}\n"
        (liteparse_dir / output_name).write_text(text)
        liteparse_files[output_name] = {"size": len(text.encode()), "mimetype": "text/plain", "extension": "txt"}
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="liteparse",
        hook_name="on_Snapshot__68_liteparse.py",
        status=ArchiveResult.StatusChoices.SUCCEEDED,
        output_str=f"liteparse/{next(iter(liteparse_files))}",
        output_files=liteparse_files,
    )
    expected = [*parsed, *[name for name in by_size if name != font_name][:7]]

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=[f"--host-resolver-rules=MAP {host} 127.0.0.1"],
        )
        context = browser.new_context(viewport={"width": 204, "height": 128}, java_script_enabled=javascript)
        page = context.new_page()
        # Record the layout the card paints before its index/LiteParse fetches
        # resolve; on a busy server that first layout is what people look at.
        page.add_init_script(
            "document.addEventListener('DOMContentLoaded', () => { window.firstLayout = "
            "[...document.querySelectorAll('.responses-thumbnail > *')].filter(tile => tile.getClientRects().length)"
            ".map(tile => tile.getBoundingClientRect().height); });",
        )
        image_requests = []
        page.on("request", lambda request: image_requests.append(request.url) if "/responses/all/" in request.url else None)
        response = page.goto(f"http://{host}:{port}/_card/{result.id}", wait_until="networkidle")
        assert response is not None
        initial_html = re.sub(r"<noscript\b[^>]*>.*?</noscript>", "", response.text(), flags=re.DOTALL)
        # Selection must happen before the browser sees fetchable image URLs;
        # lazy loading can otherwise request insertion-order tiles before JS.
        assert not re.search(r"<img\b[^>]*\bsrc=", initial_html)
        tiles = page.locator(".responses-thumbnail > *").evaluate_all(
            "tiles => tiles.filter(tile => tile.getClientRects().length).map(tile => {"
            "const box = tile.getBoundingClientRect(); return {name: tile.dataset.name, width: box.width, height: box.height};})",
        )
        page.screenshot(path=f"/tmp/archivebox-responses-card-js-{javascript}.png")

        # The card is a fixed 3x3 thumbnail grid, like LiteParse's, whether or
        # not its metadata scripts have run; extra captures must never squeeze
        # into implicit rows of thin stripes.
        assert len(tiles) == 9
        assert all(tile["height"] > 36 and tile["width"] > 60 for tile in tiles)
        if javascript:
            first_layout = page.evaluate("window.firstLayout")
            assert len(first_layout) == 9
            assert min(first_layout) > 36
            assert [tile["name"] for tile in tiles] == expected
            assert font_name not in [tile["name"] for tile in tiles]
            assert (responses_dir / font_name).read_bytes() == font_body
            # Hidden captures are never fetched: on large snapshots they would
            # queue ahead of every other card on the snapshot origin.
            assert {urlsplit(url).path.removeprefix("/responses/") for url in image_requests} <= {*by_size[:9], *parsed}
        context.close()
        browser.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("status", ["queued", "started", "paused"])
def test_empty_snapshot_keeps_live_progress_until_files_are_opened(snapshot, live_server, status, browser_runtime):
    from urllib.parse import urlsplit

    from playwright.sync_api import sync_playwright

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    snapshot.permissions = "public"
    snapshot.status = status
    snapshot.save(update_fields=["permissions", "status"])
    Path(snapshot.output_dir).mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=["--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
        )
        page = browser.new_page()
        page.goto(f"http://web.archivebox.localhost:{port}{snapshot.get_absolute_url()}")
        assert page.locator("#progress-monitor").is_visible()
        assert page.locator("#progress-monitor .progress-content").is_visible()
        assert page.locator("#snapshot-empty-state").is_visible()
        assert page.locator("#main-frame").count() == 0

        page.get_by_role("button", name=re.compile("^Other files,")).click()
        page.locator("#main-frame").wait_for()
        assert page.locator("#progress-monitor").count() == 0
        browser.close()


@pytest.mark.django_db(transaction=True)
def test_opening_files_from_queued_snapshot_stops_detached_progress_monitor(snapshot, live_server, browser_runtime):
    from urllib.parse import urlsplit

    from playwright.sync_api import sync_playwright

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    snapshot.permissions = "public"
    snapshot.status = "queued"
    snapshot.save(update_fields=["permissions", "status"])
    Path(snapshot.output_dir).mkdir(parents=True, exist_ok=True)
    errors = []
    progress_requests = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=["--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
        )
        page = browser.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
        page.on("request", lambda request: progress_requests.append(request.url) if "progress.json" in request.url else None)
        page.goto(f"http://web.archivebox.localhost:{port}{snapshot.get_absolute_url()}/index.html#all")
        page.locator("#main-frame").wait_for()
        assert page.locator("#progress-monitor").count() == 0
        # Let the real one-second polling interval and any in-flight response
        # complete: a detached panel must neither throw nor keep making requests.
        page.wait_for_timeout(2200)
        count = len(progress_requests)
        page.wait_for_timeout(2200)
        assert len(progress_requests) == count
        assert errors == []
        browser.close()


@pytest.mark.django_db(transaction=True)
def test_archivewebpage_screenshot_fills_card_on_snapshot_origin(snapshot, live_server, browser_runtime):
    from urllib.parse import urlsplit
    from playwright.sync_api import sync_playwright

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}", SERVER_SECURITY_MODE="safe-onedomain-nojsreplay")
    snapshot.permissions = "public"
    snapshot.status = snapshot.StatusChoices.SEALED
    snapshot.save(update_fields=["permissions", "status"])
    for plugin, filename, source, mime in (
        ("archivewebpage", "archivewebpage.wacz", Path(__file__).parent / "fixtures/memento/iframetest.wacz", "application/wacz"),
        ("screenshot", "screenshot.png", IMAGE_FIXTURE, "image/png"),
    ):
        path = Path(snapshot.output_dir) / plugin / filename
        path.parent.mkdir(parents=True)
        shutil.copyfile(source, path)
        ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin=plugin,
            status=ArchiveResult.StatusChoices.SUCCEEDED,
            output_str=filename,
            output_files={filename: {"size": path.stat().st_size, "mimetype": mime}},
            output_size=path.stat().st_size,
        )

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        # Only a same-origin snapshot page can change the image inside the card on load.
        page.goto(f"http://archivebox.localhost:{port}{snapshot.get_absolute_url()}/index.html#screenshot/screenshot.png")
        page.locator(".output-stack-html").click()
        for container in (".stack-cover", ".stack-tray"):
            frame = page.locator(f'{container} iframe[title="ArchiveWeb.page card"]')
            image = frame.content_frame.locator("img.screenshot-thumbnail")
            image.evaluate("img => img.decode()")
            assert image.evaluate("img => getComputedStyle(img).objectFit") == "cover"
            assert require(image.bounding_box())["height"] == pytest.approx(require(frame.bounding_box())["height"], abs=1)
        browser.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("width", [390, 1920])
def test_stack_cover_and_expanded_card_load_same_document(snapshot, live_server, browser_runtime, width):
    from urllib.parse import urlsplit
    from playwright.sync_api import sync_playwright

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    for plugin in ("singlefile", "dom", "wget", "defuddle", "mercury", "trafilatura"):
        save_output(snapshot, plugin)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=[*browser_runtime["chrome_args"], "--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
        )
        page = browser.new_page(viewport={"width": width, "height": 844})
        card_requests = []
        page.on("request", lambda request: card_requests.append(request.url) if "/_card/" in request.url else None)
        page.goto(f"http://web.archivebox.localhost:{port}{snapshot.get_absolute_url()}/index.html")
        assert "{#" not in page.locator("body").inner_text()
        cover = page.locator(".output-stack-article_text .stack-cover .thumbnail-wrapper iframe")
        cover_viewer = cover.content_frame.locator("iframe")
        cover_viewer.wait_for()
        cover_viewer.content_frame.locator("#reader").wait_for()
        assert cover_viewer.content_frame.locator("#reader").content_frame.locator("h1").inner_text(timeout=5000) == "Reading a tide table"
        assert cover.get_attribute("loading") == "lazy"
        assert cover.get_attribute("fetchpriority") == "low"
        source = cover.get_attribute("src")
        # The parked original must not duplicate its visible cover's work.
        assert card_requests.count(source) == 1
        page.locator(".output-stack-article_text").click()
        expanded = page.locator('.stack-tray .thumb-card[data-plugin-name="defuddle"] .thumbnail-wrapper iframe')
        expanded_viewer = expanded.content_frame.locator("iframe")
        expanded_viewer.wait_for()
        expanded_viewer.content_frame.locator("#reader").wait_for()
        assert (
            expanded_viewer.content_frame.locator("#reader").content_frame.locator("h1").inner_text(timeout=5000) == "Reading a tide table"
        )
        assert expanded.get_attribute("loading") == "lazy"
        assert expanded.get_attribute("fetchpriority") == "low"
        assert expanded.get_attribute("src") == source
        assert card_requests.count(source) == 2
        assert cover_viewer.get_attribute("src") == expanded_viewer.get_attribute("src")
        assert cover_viewer.content_frame.locator("body > header").is_hidden()
        assert expanded_viewer.content_frame.locator("body > header").is_hidden()
        frame = require(cover.bounding_box())
        pile = require(page.locator(".output-stack-article_text .stack-pile").bounding_box())
        assert frame["height"] > 0
        assert frame["y"] + frame["height"] <= pile["y"] + pile["height"] + 1
        page.screenshot(path="/tmp/stack-cover-mobile.png")
        browser.close()


@pytest.mark.django_db(transaction=True)
def test_extension_mhtml_uses_html_stack_and_mhtml_viewer(snapshot, live_server, browser_runtime):
    from urllib.parse import urlsplit
    from playwright.sync_api import sync_playwright
    from archivebox.core.routes_util import get_snapshot_host

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}", SERVER_SECURITY_MODE="safe-subdomains-fullreplay")
    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    host = get_snapshot_host(str(snapshot.id)).split(":")[0]

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=[f"--host-resolver-rules=MAP {host} 127.0.0.1"],
        )
        page = browser.new_page()
        page.goto(captured_page().as_uri())
        saved_text = page.locator("h1").inner_text()
        mhtml = page.context.new_cdp_session(page).send("Page.captureSnapshot", {"format": "mhtml"})["data"]
        browser.close()

    output = Path(snapshot.output_dir) / "chrome_extension_mhtml/snapshot.mhtml"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(mhtml.encode())
    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="chrome_extension_mhtml",
        status=ArchiveResult.StatusChoices.SUCCEEDED,
        output_str="chrome_extension_mhtml/snapshot.mhtml",
        output_files={"snapshot.mhtml": {"size": output.stat().st_size, "mimetype": "multipart/related"}},
    )
    outputs = snapshot.get_html_details_context()["archiveresults"]
    assert next(item for item in outputs if item["name"] == result.plugin)["output_group"] == "html"

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=[f"--host-resolver-rules=MAP {host} 127.0.0.1"],
        )
        page = browser.new_page()
        page.goto(f"http://{host}:{port}/_card/{result.id}")
        viewer = page.locator(".chrome-mhtml-thumbnail > iframe")
        revision = f"{int(result.modified_at.timestamp())}.{result.modified_at.microsecond:06d}-{get_static_cache_key()}"
        assert viewer.get_attribute("src") == f"http://{host}:{port}/chrome_extension_mhtml/snapshot.mhtml?_abx_rev={revision}&preview=1"
        rendered = viewer.content_frame.locator("iframe").content_frame.locator("h1")
        assert rendered.inner_text() == saved_text

        page.goto(f"http://{host}:{port}/chrome_extension_mhtml/snapshot.mhtml?preview=1")
        assert page.locator("iframe").content_frame.locator("h1").inner_text() == saved_text
        browser.close()
    assert output.read_bytes() == mhtml.encode()
    result.refresh_from_db()
    assert result.plugin == "chrome_extension_mhtml"


@pytest.mark.django_db(transaction=True)
def test_forumdl_card_and_full_view_render_saved_thread(snapshot, live_server, browser_runtime):
    from urllib.parse import urlsplit
    from playwright.sync_api import sync_playwright
    from archivebox.core.routes_util import get_snapshot_host

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}", SERVER_SECURITY_MODE="safe-subdomains-fullreplay")
    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    output = Path(snapshot.output_dir) / "forumdl/forum.jsonl"
    output.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(Path(__file__).parent / "fixtures/forumdl/hn-thread.jsonl", output)
    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="forumdl",
        status=ArchiveResult.StatusChoices.SUCCEEDED,
        output_str="forumdl/forum.jsonl",
    )
    host = get_snapshot_host(str(snapshot.id)).split(":")[0]
    viewer_url = f"http://{host}:{port}/forumdl/forum.jsonl?preview=1"

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=[f"--host-resolver-rules=MAP {host} 127.0.0.1"],
        )
        page = browser.new_page()
        page.goto(viewer_url)
        page.locator(".thread-title").wait_for()
        assert "Navier-Stokes" in page.locator(".thread-title").inner_text()
        assert page.locator(".comment").count() >= 1
        assert page.locator("body > header").is_visible()
        page.set_viewport_size({"width": 250, "height": 170})
        page.evaluate("window.scrollTo(0, 200)")
        assert page.evaluate("scrollY") > 0
        page.goto(f"{viewer_url}&titlebar=0")
        assert page.locator("body > header").is_hidden()
        assert page.locator("html").evaluate("e => getComputedStyle(e).overflowY") == "clip"
        assert page.locator(".thread-title").evaluate("e => getComputedStyle(e).overflowY") == "clip"
        page.evaluate("window.scrollTo(0, 200)")
        assert page.evaluate("scrollY") == 0
        page.goto(f"http://{host}:{port}/_card/{result.id}")
        embedded = page.locator("iframe")
        embedded.wait_for()
        assert page.locator("html").evaluate("e => getComputedStyle(e).overflowY") == "clip"
        revision = f"{int(result.modified_at.timestamp())}.{result.modified_at.microsecond:06d}-{get_static_cache_key()}"
        expected_card = viewer_url.replace("?preview=1", f"?_abx_rev={revision}&preview=1&titlebar=0")
        assert embedded.get_attribute("src") == expected_card
        embedded.content_frame.locator(".thread-title").wait_for()
        assert "Navier-Stokes" in embedded.content_frame.locator(".thread-title").inner_text()
        assert embedded.content_frame.locator("body > header").is_hidden()
        page.set_viewport_size({"width": 250, "height": 170})
        page.screenshot(path="/tmp/archivebox-forumdl-card-final.png")
        browser.close()


@pytest.mark.django_db(transaction=True)
def test_pdf_card_shows_pdf_fallback_without_any_preview_image(snapshot, live_server, browser_runtime):
    from urllib.parse import urlsplit
    from playwright.sync_api import sync_playwright
    from archivebox.core.routes_util import get_snapshot_host

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}", SERVER_SECURITY_MODE="safe-subdomains-fullreplay")
    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    output = Path(snapshot.output_dir) / "pdf/output.pdf"
    output.parent.mkdir(parents=True, exist_ok=True)
    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="pdf",
        status=ArchiveResult.StatusChoices.SUCCEEDED,
        output_str="pdf/output.pdf",
    )
    host = get_snapshot_host(str(snapshot.id)).split(":")[0]

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=[f"--host-resolver-rules=MAP {host} 127.0.0.1"],
        )
        page = browser.new_page(viewport={"width": 250, "height": 170})
        page.set_content("<h1>Archived page</h1>")
        output.write_bytes(page.pdf())
        page.goto(f"http://{host}:{port}/_card/{result.id}")
        page.wait_for_function("document.querySelector('#preview').complete && !document.querySelector('#preview').naturalWidth")
        assert page.locator("#fallback").is_visible()
        assert "PDF saved" in page.locator("#fallback").inner_text()
        assert page.locator("#fallback .icon").is_visible()
        assert page.locator(".label").count() == 0
        browser.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("snapshot_status", ["started", "paused"])
def test_responsive_header_and_expanded_stack_scroll_with_page(
    snapshot,
    live_server,
    tmp_path,
    browser_runtime,
    snapshot_status,
):
    import zipfile
    from urllib.parse import parse_qs, urlsplit
    from playwright.sync_api import sync_playwright

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    snapshot.permissions = "public"
    snapshot.status = snapshot_status
    snapshot.save(update_fields=["permissions", "status"])
    for plugin in ("readability", "defuddle", "mercury", "trafilatura", "htmltotext"):
        save_output(snapshot, plugin)
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="pdf",
        hook_name="on_Snapshot__50_pdf.js",
        status=ArchiveResult.StatusChoices.FAILED,
    )
    for index in range(40):
        (Path(snapshot.output_dir) / f"archive-note-{index:02}.txt").write_text(f"Saved attachment {index}")
    expected_size = snapshot.get_html_details_context()["size"]

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=["--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
        )
        page = browser.new_page()
        page.goto(f"http://web.archivebox.localhost:{port}{snapshot.get_absolute_url()}/index.html", wait_until="domcontentloaded")
        actions = page.locator(".header-url-actions")
        assert page.locator(".header-status").inner_text().split() == ["5", "1"]
        assert page.locator(".status-count-success").evaluate("e => getComputedStyle(e).backgroundColor") == "rgb(172, 212, 182)"
        assert page.locator(".status-count-failed").evaluate("e => getComputedStyle(e).backgroundColor") == "rgb(181, 42, 66)"
        assert actions.locator(".header-download-size").inner_text() == expected_size
        assert actions.locator(".header-url-edit").count() == 0
        assert actions.locator(".header-url-action").count() == 3
        assert actions.locator(".header-url-action").evaluate_all("nodes => nodes.map(e => e.getAttribute('aria-label'))") == [
            "Public",
            "Search Archive.org",
            "Download snapshot ZIP",
        ]
        assert actions.locator(".header-permission svg").count() == 1
        assert actions.locator(".header-permission").inner_text() == ""
        assert page.get_by_role("link", name="Search Archive.org", exact=True).count() == 1
        original = page.locator(".header-url-text")
        assert original.get_attribute("href") == snapshot.url
        assert original.get_attribute("target") == "_blank"
        assert (
            actions.get_by_role("link", name="Search Archive.org", exact=True).get_attribute("href")
            == f"https://web.archive.org/web/{snapshot.url}"
        )
        assert page.locator("#snapshot-output-browser").is_visible()
        assert page.locator('a[href*="download=zip"]').count() == 0
        download = actions.get_by_role("button", name="Download snapshot ZIP", exact=True)
        assert download.count() == 1
        assert download.get_attribute("aria-description") == f"5 succeeded, 1 failed, {expected_size}"
        with page.expect_download() as download_info:
            actions.locator(".header-url-download .header-status").click()
        archive_path = tmp_path / "snapshot.zip"
        download_info.value.save_as(archive_path)
        with zipfile.ZipFile(archive_path) as archive:
            for plugin in ("readability", "defuddle", "mercury", "trafilatura", "htmltotext"):
                assert any(f"/{plugin}/" in name for name in archive.namelist())
            assert archive.testzip() is None
        sizes = page.locator(".stack-size").all_text_contents()
        assert any(sizes)
        assert not any(re.search(r"\d+\.\d+\s*(KB|MB)", size) for size in sizes), sizes
        # Exercise both sides of the header/container and output-shelf breakpoints.
        for width, height in (
            (1920, 1080),
            (1440, 1000),
            (1201, 768),
            (1200, 768),
            (1199, 768),
            (1101, 768),
            (1100, 768),
            (1099, 768),
            (1024, 900),
            (1001, 768),
            (1000, 768),
            (999, 768),
            (768, 1024),
            (720, 900),
            (719, 900),
            (601, 900),
            (600, 900),
            (599, 900),
            (390, 844),
            (361, 700),
            (360, 700),
            (359, 700),
            (320, 700),
        ):
            page.set_viewport_size({"width": width, "height": height})
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert page.locator(".stack-heading").evaluate_all("""headings => headings.length > 0 && headings.every(heading => {
                const name = heading.querySelector('strong').getBoundingClientRect();
                const count = heading.querySelector('.stack-count').getBoundingClientRect();
                return heading.clientHeight === name.height && name.top === count.top && name.right <= count.left;
            })"""), width
            if width >= 1000:
                article = page.locator(".output-stack-article_text")
                assert (
                    require(article.locator(".stack-size").bounding_box())["y"]
                    == require(article.locator("strong").first.bounding_box())["y"]
                )
            logo = page.locator(".header-archivebox img").bounding_box()
            url = page.locator(
                ".header-url" if width >= 720 else ".header-url-location" if width > 600 else ".header-url-text",
            ).bounding_box()
            assert logo is not None
            assert logo["x"] >= 0 and logo["width"] >= 30
            assert url is not None
            assert logo["x"] + logo["width"] <= url["x"]
            if width > 1100:
                assert url["x"] == 104
            favicon = page.locator(".header-url-favicon").bounding_box()
            assert favicon is not None
            assert favicon["width"] == favicon["height"] == 22
            if width > 600:
                assert favicon["x"] >= url["x"]
                assert favicon["x"] + favicon["width"] <= require(page.locator(".header-url-text").bounding_box())["x"]
            else:
                title_box = page.locator(".header-title-text").bounding_box()
                assert favicon["y"] >= url["y"] + url["height"]
                assert title_box is not None
                assert abs(favicon["y"] + favicon["height"] / 2 - title_box["y"] - title_box["height"] / 2) < 1
                assert "." not in actions.locator(".mobile-size").inner_text()
            if width > 480:
                assert url["height"] == 28
            if width >= 720:
                assert require(page.locator(".header-top").bounding_box())["height"] == 44
            assert page.locator("#main-frame-wrapper, #main-frame").evaluate_all(
                "elements => elements.every(el => getComputedStyle(el).borderTopWidth === '0px')",
            )
            assert page.locator(".header-url .header-title-text").count() == 1
            status_box = actions.locator(".header-status").bounding_box()
            permission_box = actions.locator(".header-permission").bounding_box()
            assert status_box is not None
            assert status_box["height"] == 22
            assert permission_box is not None
            assert (
                permission_box["height"]
                == require(actions.get_by_role("link", name="Search Archive.org", exact=True).bounding_box())["height"]
            )
            download_box = actions.locator(".header-url-download").bounding_box()
            assert download_box is not None
            assert status_box["x"] >= download_box["x"]
            assert status_box["x"] + status_box["width"] <= download_box["x"] + download_box["width"]
            assert actions.locator(".header-status").evaluate("e => e.tagName") == "SPAN"
            action_box = require(actions.bounding_box())
            captures_box = require(page.locator(".header-capture-row").bounding_box())
            assert abs(captures_box["y"] - action_box["y"]) <= 1
            assert action_box["x"] + action_box["width"] <= captures_box["x"]
            if width >= 720:
                assert abs(action_box["y"] - url["y"]) <= 1
                assert action_box["x"] >= url["x"]
                assert action_box["x"] + action_box["width"] <= url["x"] + url["width"]
            else:
                assert action_box["y"] >= url["y"] + url["height"]
            assert action_box["x"] >= 0
            expected_toggle_width = 32 if width <= 600 else 20
            assert action_box["x"] + action_box["width"] <= width - expected_toggle_width
            assert page.locator('.header-url-actions [aria-label="Search Archive.org"]').is_visible()
            controls = page.locator(
                ".header-badges > .badge, .year-variants > summary, .selected-capture > summary",
            )
            for control in controls.all():
                if control.is_visible():
                    assert require(control.bounding_box())["height"] == 28
            toggle = page.get_by_role("button", name="Toggle saved outputs", exact=True)
            toggle_box = toggle.bounding_box()
            header_box = page.locator(".header-top").bounding_box()
            assert toggle_box is not None
            assert toggle_box["width"] == expected_toggle_width
            assert header_box is not None
            assert toggle_box["height"] == header_box["height"]
            assert toggle_box["x"] + toggle_box["width"] == width
            toggle.click()
            assert toggle.get_attribute("aria-expanded") == "false"
            assert not page.locator("#snapshot-output-browser").is_visible()
            toggle.click()
            assert toggle.get_attribute("aria-expanded") == "true"
            assert page.locator("#snapshot-output-browser").is_visible()
            page.locator(".header-top").click(position={"x": 2, "y": 2})
            assert toggle.get_attribute("aria-expanded") == "false", f"Navbar background did not collapse at {width}px"
            page.locator(".header-top").click(position={"x": 2, "y": 2})
            assert toggle.get_attribute("aria-expanded") == "true"
            year_menu = page.locator(".year-variants").first
            year_menu.locator("summary").click()
            assert year_menu.get_attribute("open") is not None
            assert year_menu.locator(".snapshot-variants-list").evaluate("e => getComputedStyle(e).overflowY") == "visible"
            assert toggle.get_attribute("aria-expanded") == "true"
            year_menu.locator("summary").click()
            article = page.locator(".output-stack-article_text")
            article.click()
            assert article.get_attribute("aria-expanded") == "true", width
            # The collapse button points at the expanded stack, including when the shelf wraps.
            bounds = require(article.locator(".stack-pile").bounding_box())
            caret = require(page.get_by_role("button", name="Collapse stack", exact=True).bounding_box())
            assert abs(caret["x"] + caret["width"] / 2 - bounds["x"] - bounds["width"] / 2) <= 1, width
            assert abs(caret["y"] + caret["height"] / 2 - bounds["y"] - bounds["height"]) <= 16, width
            assert 0 <= require(page.locator("#stack-tray").bounding_box())["y"] - bounds["y"] - bounds["height"] <= 16
            assert page.locator("#stack-tray .card-title-size").evaluate_all("""sizes => sizes.length > 0 && sizes.every(size => {
                const header = size.closest('h2').getBoundingClientRect(), box = size.getBoundingClientRect();
                return box.top >= header.bottom || (box.left >= header.left && box.right <= header.right &&
                    box.top >= header.top && box.bottom <= header.bottom && size.scrollWidth === size.clientWidth);
            })"""), width
            for file_list in page.locator(".other-files-preview > .loose-items").all():
                assert file_list.evaluate("e => getComputedStyle(e).overflowY") == "clip"
                assert file_list.evaluate("e => { e.scrollTop = 50; return e.scrollTop === 0 }")
            stack = page.locator(".header-bottom")
            assert stack.evaluate("e => getComputedStyle(e).overflowY") == "visible"
            frame = page.locator("#main-frame-wrapper").bounding_box()
            assert frame is not None
            assert frame["y"] >= require(stack.bounding_box())["y"] + require(stack.bounding_box())["height"] - 1
            assert frame["height"] > 0
            assert frame["height"] >= height * 0.4 - 1
            assert stack.evaluate("e => e.scrollHeight === e.clientHeight && e.scrollTop === 0")
            page.locator("#main-frame-wrapper").scroll_into_view_if_needed()
            bounds = page.locator("#main-frame-wrapper").evaluate(
                "e => ({bottom: e.getBoundingClientRect().bottom + scrollY, pageHeight: document.documentElement.scrollHeight})",
            )
            assert bounds["bottom"] <= bounds["pageHeight"] + 1, bounds
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            # Anchor the actual button away from the viewport edge. The preview
            # iframe can resize between scrolling the article and pressing close.
            close = page.get_by_role("button", name="Collapse stack", exact=True)
            close.evaluate("e => e.scrollIntoView({block: 'center', behavior: 'instant'})")
            close.click()
            assert article.get_attribute("aria-expanded") == "false", width

        # Keep the populated tray open while rotating a phone and resizing into
        # a short window. Its lower cards remain selectable through page
        # scrolling, without turning the header into a nested scroll area.
        page.set_viewport_size({"width": 390, "height": 844})
        group = page.locator(".output-stack-article_text")
        group.click()
        stack = page.locator(".header-bottom")
        from archivebox.plugins.discovery import get_snapshot_role_names

        bottom_card = page.locator("#stack-tray .thumb-card").last
        header_position = """e => ({
            top: e.getBoundingClientRect().top,
            scrollY: window.scrollY,
            width: window.innerWidth,
            height: window.innerHeight,
        })"""
        for width, height in ((390, 844), (844, 390), (640, 240), (390, 844), (1920, 1080)):
            page.set_viewport_size({"width": width, "height": height})
            assert group.get_attribute("aria-expanded") == "true"
            baseline_header = page.locator(".header-top").evaluate(header_position)
            assert abs(baseline_header["top"] + baseline_header["scrollY"]) <= 1, baseline_header
            # With the tray directly below the first row, the last card can
            # already be visible. Center it to exercise document scrolling.
            bottom_card.evaluate("e => e.scrollIntoView({block: 'center', behavior: 'instant'})")
            assert stack.evaluate("e => e.scrollTop === 0 && e.scrollHeight === e.clientHeight")
            if height <= 844:
                assert page.evaluate("scrollY") > 0
            link = bottom_card.locator('a[target="preview"]').first
            link.click()
            assert "selected-card" in require(bottom_card.get_attribute("class"))
            selected_path = require(bottom_card.get_attribute("data-output-path"))
            # A card only lists its own output folder, even with several readers.
            selected_url = urlsplit(require(page.locator("#main-frame").get_attribute("src")))
            folder, filename = selected_path.rsplit("/", 1)
            selection = parse_qs(selected_url.query)
            assert "card" not in selection
            if folder in get_snapshot_role_names("files"):
                assert selected_url.path.endswith(f"/{folder}/")
                assert selection["files"] == ["1"]
                assert selection["browse_focus"] == [filename]
                assert selection["browse_mode"] == ["preview"]
                from archivebox.plugins.discovery import get_file_previewers

                assert selection.get("previewer", []) == list(get_file_previewers(selected_path))[:1]
            else:
                # Plugins without a file listing keep their own standalone preview.
                assert selected_url.path.endswith(f"/{folder}/{filename}")
                assert selection["preview"] == ["1"]
                assert "files" not in selection
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            # Preview sizing can scroll-anchor the page between browser calls.
            # Read viewport position and scroll offset in the same JS execution.
            scrolled_header = page.locator(".header-top").evaluate(header_position)
            assert abs(scrolled_header["top"] + scrolled_header["scrollY"]) <= 1, (baseline_header, scrolled_header)
            preview_box = page.locator("#main-frame").bounding_box()
            wrapper_box = page.locator("#main-frame-wrapper").bounding_box()
            assert preview_box is not None
            assert preview_box["height"] >= height * 0.4 - 1, (width, height, preview_box)
            progress = page.locator("#snapshot-progress-wrapper")
            monitor = progress.locator("#progress-monitor")
            details = monitor.locator(".progress-content")
            progress_heights = progress.evaluate(
                """e => ({
                    wrapper: e.getBoundingClientRect().height,
                    monitor: e.querySelector('#progress-monitor').getBoundingClientRect().height,
                })""",
            )
            assert progress_heights["monitor"] <= progress_heights["wrapper"], (width, height, progress_heights)
            assert details.evaluate("e => e.scrollHeight === e.clientHeight && e.scrollTop === 0")
            assert details.evaluate("e => getComputedStyle(e).overflowY") == "visible"
            assert monitor.locator(".tree-container").evaluate("e => e.scrollHeight === e.clientHeight && e.scrollTop === 0")
            # These viewport rectangles must also come from one layout: preview
            # loads can change scroll anchoring between separate browser calls.
            progress_bounds = details.evaluate(
                """e => ({
                    details: e.getBoundingClientRect().toJSON(),
                    preview: document.querySelector('#main-frame').getBoundingClientRect().toJSON(),
                    scrollY: window.scrollY,
                })""",
            )
            assert progress_bounds["details"]["y"] + progress_bounds["details"]["height"] <= progress_bounds["preview"]["y"] + 1, (
                width,
                height,
                progress_bounds,
            )
            progress_size = progress.evaluate(
                """e => ({
                    wrapper: e.getBoundingClientRect().height,
                    header: e.querySelector('#progress-monitor .header-bar').getBoundingClientRect().height,
                    content: e.querySelector('#progress-monitor .progress-content').scrollHeight,
                })""",
            )
            natural_progress = progress_size["header"] + progress_size["content"] + 1
            expected_progress = natural_progress
            assert abs(progress_size["wrapper"] - expected_progress) <= 1, (
                width,
                height,
                progress_size,
                expected_progress,
            )
            assert wrapper_box is not None
            assert wrapper_box["height"] >= height * 0.4 - 1
            # Loading the selected output can resize the page and scroll-anchor it.
            # Compare geometry from the same layout, not an earlier viewport rect.
            bounds = page.locator("#main-frame").evaluate(
                "e => ({bottom: e.getBoundingClientRect().bottom + scrollY, pageHeight: document.documentElement.scrollHeight})",
            )
            assert bounds["bottom"] <= bounds["pageHeight"] + 1, bounds
        page.get_by_role("button", name="Collapse stack", exact=True).click()
        assert group.get_attribute("aria-expanded") == "false"
        # Collapsing a stack need not scroll the window back to the top.
        collapsed_header = page.locator(".header-top").evaluate(header_position)
        assert abs(collapsed_header["top"] + collapsed_header["scrollY"]) <= 1, collapsed_header
        page.set_viewport_size({"width": 640, "height": 240})
        page.get_by_role("button", name="Toggle saved outputs", exact=True).click()
        assert not page.locator(".header-bottom").is_visible()
        # Even paused/idle details should get a readable line when the output
        # tray is collapsed, rather than shrinking to a few pixels beside a
        # preview that unnecessarily requested the entire remaining height.
        assert require(details.bounding_box())["height"] >= 31
        assert require(page.locator("#main-frame").bounding_box())["height"] > 0
        assert page.evaluate("scrollY") == 0
        page.get_by_role("button", name="Toggle saved outputs", exact=True).click()
        page.locator(".output-stack-other").click()
        files_card = page.locator("#stack-tray [data-other-files]")
        file_list = files_card.locator(".loose-items")
        file_list.get_by_text("archive-note-39.txt", exact=False).wait_for(state="attached")
        assert file_list.evaluate("e => e.scrollHeight > e.clientHeight && getComputedStyle(e).overflowY === 'clip'")
        assert file_list.evaluate("e => { e.scrollTop = 100; return e.scrollTop === 0 }")
        with page.expect_popup() as opened:
            files_card.get_by_title("Browse all snapshot files", exact=True).click()
        files_page = opened.value
        files_page.wait_for_load_state("domcontentloaded")
        assert files_page.get_by_text("archive-note-39.txt", exact=True).is_visible()
        files_page.close()
        browser.close()


def test_ios_phone_header_keeps_actions_and_capture_date_on_one_row(snapshot, live_server, browser_runtime):
    from urllib.parse import urlsplit
    from playwright.sync_api import sync_playwright

    port = urlsplit(live_server.url).port
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=["--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
        )
        for native_app in (False, True):
            page = browser.new_page(
                viewport={"width": 390, "height": 844},
                user_agent=IPHONE_USER_AGENT if native_app else None,
            )
            page.goto(f"http://web.archivebox.localhost:{port}{snapshot.get_absolute_url()}/index.html", wait_until="domcontentloaded")
            for width in (390, 320, 768) if native_app else (390, 320):
                page.set_viewport_size({"width": width, "height": 844})
                actions = page.locator(".header-url-actions").bounding_box()
                captures = page.locator(".header-capture-row").bounding_box()
                assert actions is not None
                assert captures is not None
                assert abs(actions["y"] - captures["y"]) < 1
                assert actions["x"] + actions["width"] <= captures["x"]
                assert captures["x"] + captures["width"] <= width
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                header = page.locator(".header-top").bounding_box()
                toggle = page.get_by_role("button", name="Toggle saved outputs").bounding_box()
                assert header is not None
                assert toggle is not None
                assert abs(toggle["x"] + toggle["width"] - header["x"] - header["width"]) <= 1
                assert toggle["width"] == 32
                if width <= 600:
                    assert toggle["y"] == header["y"]
                    assert toggle["height"] == header["height"]

        browser.close()


@pytest.mark.django_db(transaction=True)
def test_capture_badge_lists_all_dates_and_marks_selected_capture(snapshot, live_server, tmp_path, browser_runtime):
    from datetime import datetime, timezone
    from urllib.parse import urlsplit
    from playwright.sync_api import sync_playwright
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    snapshot.bookmarked_at = datetime(2026, 9, 23, 12, tzinfo=timezone.utc)
    snapshot.permissions = "public"
    snapshot.save(update_fields=["bookmarked_at", "permissions"])
    copies = [snapshot]
    for date in (datetime(2025, 3, 2, 12, tzinfo=timezone.utc), datetime(2026, 6, 1, 12, tzinfo=timezone.utc)):
        crawl = Crawl.objects.create(urls=snapshot.url, created_by=snapshot.crawl.created_by)
        copies.append(Snapshot.objects.create(url=snapshot.url, crawl=crawl, permissions="public", bookmarked_at=date))
    for copy in copies:
        save_output(copy, "defuddle")

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=["--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
        )
        page = browser.new_page()
        for selected, expected_year, expected_date in ((snapshot, "2026", "2026-09-23"), (copies[1], "2025", "2025-03-02")):
            page.goto(f"http://web.archivebox.localhost:{port}{selected.get_absolute_url()}/index.html", wait_until="domcontentloaded")
            group = page.locator(".capture-year")
            assert group.count() == 1
            assert group.locator(".year-capture-count").inner_text() == "3"
            assert group.get_by_label(f"All captures; selected {expected_date}", exact=True).count() == 1
            assert group.locator(".header-date").inner_text() == expected_date
            assert group.locator("details").count() == 1
            assert page.locator(".header-date").count() == 1
            assert "CAPTURES" not in page.locator(".header-capture-row").inner_text().upper()
            for width, height in ((1440, 1000), (768, 1024), (390, 844), (320, 700)):
                page.set_viewport_size({"width": width, "height": height})
                year = group.locator(".year-label").bounding_box()
                date = group.locator(".header-date").bounding_box()
                assert date is not None
                assert year is not None
                assert abs(year["y"] - date["y"]) < 1
                assert abs(year["x"] + year["width"] - date["x"]) < 1
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                page.screenshot(path=str(tmp_path / f"year-badges-{expected_year}-{width}.png"))
            menu = group.locator(".snapshot-variants-list")
            group.locator(".year-label").click()
            assert menu.is_visible()
            assert menu.locator("a").count() == 3
            assert menu.locator('[aria-current="page"]').count() == 1
            assert menu.locator('[aria-current="page"]').inner_text().startswith(expected_date)
            assert {text.strip().split()[0] for text in menu.locator("a").all_text_contents()} == {"2025-03-02", "2026-06-01", "2026-09-23"}
            group.locator(".header-date").click()
            assert not menu.is_visible()
            group.locator(".header-date").click()
            assert menu.is_visible()
            assert menu.locator("a").count() == 3
            other_date = "2025-03-02" if expected_year == "2026" else "2026-09-23"
            menu.get_by_role("link", name=re.compile(other_date)).click()
            assert page.locator(".header-date").inner_text() == other_date
            page.locator(".header-date").click()
            assert page.locator('.snapshot-variants-list [aria-current="page"]').inner_text().startswith(other_date)
        browser.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("selection", ["", "#singlefile/content.html?reader=1#section"])
def test_refreshed_output_replaces_warm_snapshot_without_disabling_cache(snapshot, live_server, browser_runtime, selection):
    from concurrent.futures import ThreadPoolExecutor

    import hashlib
    import json
    from urllib.parse import parse_qs, urlsplit

    from playwright.sync_api import sync_playwright

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    snapshot.permissions = "public"
    snapshot.save()
    result = save_output(snapshot, "singlefile")
    output = snapshot.output_dir / "singlefile/content.html"
    hashes = snapshot.output_dir / "hashes/hashes.json"
    hashes.parent.mkdir(exist_ok=True)

    def record_bytes():
        digest = hashlib.sha256(output.read_bytes()).hexdigest()
        hashes.write_text(json.dumps({"files": [{"path": "singlefile/content.html", "hash": digest}]}))
        result.output_files = {"content.html": {"size": output.stat().st_size, "mimetype": "text/html", "sha256": digest}}
        result.save(update_fields=["output_files", "modified_at"])
        ArchiveResult.objects.update_or_create(
            snapshot=snapshot,
            plugin="hashes",
            hook_name="on_Snapshot__93_hashes.py",
            defaults={"status": "succeeded", "output_str": "hashes.json", "output_files": {"hashes.json": {"size": hashes.stat().st_size}}},
        )
        snapshot.save(update_fields=["modified_at"])

    record_bytes()
    target = f"http://web.archivebox.localhost:{port}{snapshot.get_absolute_url()}/index.html{selection}"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=["--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
        )
        try:
            page = browser.new_page()
            page.goto(target, wait_until="domcontentloaded")
            frame = page.frame_locator("#main-frame").frame_locator("#document")
            assert frame.locator("h1").inner_text() == "Reading a tide table"
            first_src = page.locator("#main-frame").get_attribute("src")
            assert first_src
            revision = parse_qs(urlsplit(first_src).query)["_abx_rev"]
            assert revision[0].endswith(f"-{get_static_cache_key()}")
            direct = page.locator('.thumb-card[data-plugin-name="singlefile"] a[target="preview"]').first.get_attribute("href")
            assert parse_qs(urlsplit(require(direct)).query)["_abx_rev"] == revision
            # The thumbnail and main viewer render the same saved bytes. Their
            # cache version must agree even when the snapshot row changed later.
            card = page.locator('.stack-cover iframe[title="SingleFile card"]')
            asset = card.content_frame.locator("iframe")
            assert asset.content_frame.locator("h1").inner_text() == "Reading a tide table"
            card_src = asset.get_attribute("src")
            assert card_src
            assert parse_qs(urlsplit(first_src).query)["_abx_rev"] == parse_qs(urlsplit(card_src).query)["_abx_rev"]
            # A normal revisit must keep the same cache key, not a random timestamp.
            page.goto("about:blank")
            page.goto(target, wait_until="domcontentloaded")
            assert frame.locator("h1").inner_text() == "Reading a tide table"
            assert page.locator("#main-frame").get_attribute("src") == first_src
            output.write_text(output.read_text().replace("Reading a tide table", "Updated tide table"))
            with ThreadPoolExecutor(max_workers=1) as executor:
                executor.submit(record_bytes).result()
            page.goto("about:blank")
            # Obtain fresh detail HTML while retaining the cached archive in this browser.
            page.goto(target.replace("/index.html", "/index.html?view=refreshed"), wait_until="domcontentloaded")
            assert frame.locator("h1").inner_text() == "Updated tide table"
            refreshed_src = page.locator("#main-frame").get_attribute("src")
            assert refreshed_src and refreshed_src != first_src
            if selection:
                assert parse_qs(urlsplit(refreshed_src).query)["reader"] == ["1"]
                assert urlsplit(refreshed_src).fragment == "section"
            document = urlsplit(frame.locator("html").evaluate("() => location.href"))
            raw_url = document._replace(query="&".join(filter(None, (document.query, "raw=1"))), fragment="").geturl()
            with localhost_session() as http:
                raw = http.get(raw_url, timeout=10)
                assert raw.status_code == 200
                assert "immutable" in raw.headers["cache-control"]
                assert raw.content == output.read_bytes()
        finally:
            browser.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("plugin", ["singlefile", "dom", "wget", "readability", "mercury", "defuddle"])
def test_refreshed_card_replaces_warm_nested_output(snapshot, live_server, browser_runtime, plugin):
    from concurrent.futures import ThreadPoolExecutor
    from urllib.parse import urlsplit

    from playwright.sync_api import sync_playwright

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    snapshot.permissions = "public"
    snapshot.save()
    result = save_output(snapshot, plugin)
    output = snapshot.output_dir / plugin / "content.html"
    target = f"http://web.archivebox.localhost:{port}{snapshot.get_absolute_url()}/index.html"

    def update_result():
        result.save(update_fields=["modified_at"])
        snapshot.save(update_fields=["modified_at"])

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=["--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
        )
        try:
            page = browser.new_page()
            page.goto(target, wait_until="domcontentloaded")
            card = page.locator(f'iframe[title="{get_plugin_catalog()[plugin].config.title} card"]').first
            nested = card.content_frame.locator("iframe")
            leaf = nested.content_frame
            if plugin in {"readability", "mercury", "defuddle"}:
                leaf = leaf.frame_locator("#reader")
            assert leaf.locator("h1").inner_text() == "Reading a tide table"
            original_card = card.get_attribute("src")
            original_output = nested.get_attribute("src")
            page.goto("about:blank")
            page.goto(target, wait_until="domcontentloaded")
            assert leaf.locator("h1").inner_text() == "Reading a tide table"
            assert card.get_attribute("src") == original_card
            assert nested.get_attribute("src") == original_output
            output.write_text(output.read_text().replace("Reading a tide table", "Updated tide table"))
            with ThreadPoolExecutor(max_workers=1) as executor:
                executor.submit(update_result).result()
            page.goto("about:blank")
            page.goto(target + "?view=refreshed", wait_until="domcontentloaded")
            assert leaf.locator("h1").inner_text() == "Updated tide table"
            assert card.get_attribute("src") != original_card
            assert nested.get_attribute("src") != original_output
            assert card.get_attribute("loading") == "lazy"
            assert card.get_attribute("fetchpriority") == "low"
        finally:
            browser.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("plugin", ["accessibility", "hashes", "headers", "dns", "consolelog", "seo", "title", "redirects", "chrome"])
def test_refreshed_metadata_card_replaces_warm_saved_output(snapshot, live_server, browser_runtime, plugin):
    from concurrent.futures import ThreadPoolExecutor
    import json
    from urllib.parse import urlsplit
    from playwright.sync_api import expect, sync_playwright
    from archivebox.plugins.discovery import get_snapshot_role_names

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    snapshot.permissions = "public"
    snapshot.save()
    filename = {
        "chrome": "navigation.json",
        "consolelog": "console.jsonl",
        "title": "title.txt",
        "dns": "dns.jsonl",
        "redirects": "redirects.jsonl",
    }.get(plugin, plugin + ".json")
    output = snapshot.output_dir / plugin / filename
    output.parent.mkdir(parents=True)

    def saved_bytes(marker):
        url = "https://archivebox.io/tests/" + marker
        values = {
            "accessibility": {"url": snapshot.url, "tree": {"role": "RootWebArea", "name": marker}, "headings": [], "iframes": []},
            "hashes": {
                "files": [{"path": marker + ".html", "size": 12, "hash": "a" * 64}],
                "metadata": {"file_count": 1, "total_size": 12},
                "root_hash": "a" * 64,
            },
            "headers": {"url": url, "response_headers": {"x-capture-title": marker}},
            "dns": {"hostname": marker, "ip": "127.0.0.1"},
            "consolelog": {"text": marker, "type": "log"},
            "seo": {"title": marker, "url": url},
            "redirects": {"type": "initial", "to_url": url},
            "chrome": {"url": url, "finalUrl": url, "status": 200},
        }
        return (marker if plugin == "title" else json.dumps(values[plugin])).encode()

    output.write_bytes(saved_bytes("OriginalCapture"))
    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin=plugin,
        status=ArchiveResult.StatusChoices.SUCCEEDED,
        output_str=filename,
        output_files={filename: {"size": output.stat().st_size, "mimetype": "text/plain" if plugin == "title" else "application/json"}},
    )
    target = f"http://web.archivebox.localhost:{port}{snapshot.get_absolute_url()}/index.html"

    def update_result():
        result.save(update_fields=["modified_at"])
        snapshot.save(update_fields=["modified_at"])

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=["--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
        )
        try:
            page = browser.new_page()
            page.goto(target, wait_until="domcontentloaded")
            card = page.locator(f'.stack-cover iframe[title="{get_plugin_catalog()[plugin].config.title} card"]')
            leaf = card.content_frame.frame_locator("iframe")
            expect(leaf.locator("body")).to_contain_text("OriginalCapture")
            original_card = card.get_attribute("src")
            page.goto("about:blank")
            output.write_bytes(saved_bytes("RefreshedCapture"))
            with ThreadPoolExecutor(max_workers=1) as executor:
                executor.submit(update_result).result()
            page.goto(target + "?view=refreshed", wait_until="domcontentloaded")
            assert card.get_attribute("src") != original_card
            expect(leaf.locator("body")).to_contain_text("RefreshedCapture")
            card.locator("xpath=ancestor::button").click()
            listing = page.frame_locator("#main-frame")
            # Released plugins may still use the standalone viewer. Check
            # the same output and revision inside either presentation.
            uses_files = plugin in get_snapshot_role_names("files")
            full = listing
            if uses_files:
                expect(listing.locator(".toolbar #filename")).to_have_text(output.name)
                expect(listing.locator("body > header")).to_have_count(0)
                full = listing.frame_locator('iframe[name="file-preview"]')
                expect(full.locator("body > header")).to_be_hidden()
                with page.expect_download() as download:
                    listing.locator(".toolbar #download").click()
                assert download.value.path().read_bytes() == saved_bytes("RefreshedCapture")
            expect(full.locator("body")).to_contain_text("RefreshedCapture")
            # Metadata tables load asynchronously. They must resize the
            # snapshot in both the file browser and older standalone views.
            expect(page.locator("#main-frame")).to_have_attribute("data-size-mode", "content")
            with localhost_session() as http:
                for link in ("#download", "#raw"):
                    href = full.locator(link).evaluate("node => node.href")
                    response = http.get(href, timeout=10)
                    assert response.status_code == 200
                    assert b"RefreshedCapture" in response.content
                    if link == "#download":
                        assert response.content == saved_bytes("RefreshedCapture")
                    assert "_abx_rev=" in href
            if uses_files:
                listing.locator('[data-view="source"]').click()
                expect(full.locator("pre")).to_contain_text("RefreshedCapture")
                listing.locator('[data-view="card"]').click()
                expect(full.locator("body")).to_contain_text("RefreshedCapture")

        finally:
            browser.close()


@pytest.mark.parametrize(
    ("plugins", "expected"),
    [
        (("archivewebpage", "singlefile", "chrome_mhtml", "screenshot"), "singlefile"),
        (("archivewebpage", "chrome_extension_singlefile", "chrome_mhtml", "screenshot"), "chrome_extension_singlefile"),
        (("archivewebpage", "chrome_mhtml", "screenshot"), "chrome_mhtml"),
        (("archivewebpage", "screenshot"), "screenshot"),
        (("archivewebpage", "chrome_extension_screenshot"), "chrome_extension_screenshot"),
        (("archivewebpage", "chrome_extension_viewport"), "chrome_extension_viewport"),
        (("pdf",), "pdf"),
        (("archivewebpage",), "archivewebpage"),
    ],
)
def test_initial_preview_prefers_portable_outputs(snapshot, plugins, expected):
    # Initial content must remain useful when the browser cannot start a snapshot
    # worker. This selection is independent of the existing output-card ordering.
    for plugin in plugins:
        save_output(snapshot, plugin)
    context = snapshot.get_html_details_context()
    assert context["best_result"]["name"] == expected
    assert {output["name"] for output in context["archiveresults"]} == set(plugins)


def test_metadata_priority_matches_rendered_snapshot_and_file_piles(snapshot, admin_client, settings):
    from django.test import Client
    from lxml.html import fromstring

    from archivebox.tests.conftest import WEB_TEST_HOST

    preferred = [
        "chrome",
        "dns",
        "tlsnotary",
        "sslcerts",
        "headers",
        "redirects",
        "title",
        "seo",
        "accessibility",
        "ssl",
        "favicon",
        "consolelog",
        "parse_dom_outlinks",
        "parse_html_urls",
        "parse_txt_urls",
        "parse_rss_urls",
        "parse_jsonl_urls",
        "hashes",
        "opentimestamps",
    ]
    for plugin in reversed(preferred):
        extra = ("second.html", "third.html") if plugin in {"opentimestamps", "ssl", "parse_rss_urls"} else ()
        save_output(snapshot, plugin, extra_files=extra)
    save_output(snapshot, "singlefile")
    save_output(snapshot, "screenshot")
    snapshot.permissions = "public"
    snapshot.status = snapshot.StatusChoices.SEALED
    snapshot.save()
    settings.PUBLIC_INDEX = True

    visitor = Client()
    response = visitor.get(snapshot.get_absolute_url(), HTTP_HOST=WEB_TEST_HOST)
    assert response.status_code == 200
    detail = fromstring(response.content)
    assert detail.xpath('//*[@data-output-group="metadata"]/@data-plugin-name') == preferred
    assert detail.xpath('//*[@data-output-group="html"]/@data-plugin-name') == ["singlefile"]
    assert detail.xpath('//*[@data-output-group="images"]/@data-plugin-name') == ["screenshot"]

    for response in (
        admin_client.get("/admin/core/snapshot/", HTTP_HOST=ADMIN_TEST_HOST),
        visitor.get("/public/", HTTP_HOST=WEB_TEST_HOST),
    ):
        assert response.status_code == 200
        assert _file_pile_plugin_order(response.content, "metadata") == [preferred[0], *preferred]


def test_specific_media_precedes_large_generic_responses(snapshot, admin_client):
    for plugin, extra in (
        ("responses", ("two.html", "three.html", "four.html", "five.html")),
        ("forumdl", ()),
        ("git", ("two.html",)),
        ("ytdlp", ("two.html", "three.html")),
        ("papersdl", ()),
        ("liteparse", ()),
    ):
        save_output(snapshot, plugin, extra_files=extra)

    outputs = snapshot.get_html_details_context()["archiveresults"]
    expected = ["papersdl", "ytdlp", "git", "forumdl", "responses"]
    assert [output["name"] for output in outputs if output["output_group"] == "embedded_media"] == expected
    assert [output["name"] for output in outputs if output["output_group"] == "images"] == ["liteparse"]

    response = admin_client.get("/admin/core/snapshot/", HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    assert _file_pile_plugin_order(response.content, "embedded_media") == [expected[0], *expected]


def test_generic_media_remains_last_even_with_explicit_presentation_rank():
    from archivebox.plugins.output_groups import order_snapshot_outputs

    outputs = order_snapshot_outputs(
        [
            {"name": "liteparse", "output_group": "embedded_media", "output_order": 0},
            {"name": "responses", "output_group": "embedded_media", "output_order": 1},
            {"name": "git", "output_group": "embedded_media", "output_order": 20},
        ],
    )
    assert [output["name"] for output in outputs] == ["git", "liteparse", "responses"]


@pytest.mark.django_db(transaction=True)
def test_snapshot_preview_fills_viewport_below_snapshot_header(snapshot, live_server, browser_runtime):
    from urllib.parse import urlsplit

    from playwright.sync_api import sync_playwright

    snapshot.permissions = "public"
    snapshot.status = snapshot.StatusChoices.SEALED
    snapshot.save()
    save_output(snapshot, "archivewebpage", "index.html")
    port = urlsplit(live_server.url).port
    target = f"http://web.archivebox.localhost:{port}{snapshot.get_absolute_url()}/index.html"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(target, wait_until="domcontentloaded")
        frame = page.locator("#main-frame")
        frame.wait_for()
        for width, height in ((1280, 900), (399, 1827), (390, 844)):
            page.set_viewport_size({"width": width, "height": height})
            for expanded in (True, False):
                toggle = page.get_by_role("button", name="Toggle saved outputs", exact=True)
                if (toggle.get_attribute("aria-expanded") == "true") != expanded:
                    toggle.click()
                bounds = frame.evaluate(
                    """e => ({ bottom: e.getBoundingClientRect().bottom + scrollY,
                        top: e.getBoundingClientRect().top + scrollY,
                        viewport: innerHeight, documentHeight: document.scrollingElement.scrollHeight })""",
                )
                assert bounds["bottom"] >= bounds["viewport"] - 1, (width, height, expanded, bounds)
                assert bounds["bottom"] <= bounds["documentHeight"] + 1, bounds
                assert bounds["bottom"] - bounds["top"] >= height * 0.8 - 1, bounds
        browser.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("native_app", [False, True])
def test_mobile_snapshot_long_title_uses_space_before_tags(snapshot, live_server, browser_runtime, native_app, tmp_path):
    from urllib.parse import urlsplit

    from playwright.sync_api import expect, sync_playwright

    from archivebox.core.models import Snapshot

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    snapshot.permissions = "public"
    snapshot.title = "Buy Wholesale LA Solar 720W Bifacial Modules for Large Residential Installations"
    snapshot.save(update_fields=["permissions", "title"])
    tags = ["marvelous-tabs-2026-10-20"]
    snapshot.save_tags(tags)
    busy_snapshot = Snapshot.objects.create(
        crawl=snapshot.crawl,
        url="https://example.com/many-tags",
        title=snapshot.title,
        permissions="public",
    )
    busy_snapshot.save_tags([*tags, "physics", "solar", "research", "photovoltaic", "energy"])

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=browser_runtime["chrome_args"],
        )
        page = browser.new_page(
            viewport={"width": 440, "height": 844},
            user_agent=IPHONE_USER_AGENT if native_app else None,
        )
        title = page.get_by_role("heading", name=snapshot.title)
        summary = page.locator(".header-tags > summary")

        def measure(record, label):
            page.goto(f"http://web.archivebox.localhost:{port}{record.get_absolute_url()}/index.html", wait_until="domcontentloaded")
            expect(title).to_be_visible()
            page.evaluate(
                "() => document.fonts.ready.then(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))",
            )
            page.locator(".header-top").screenshot(path=str(tmp_path / f"{label}-{native_app}.png"))
            return (
                title.bounding_box(),
                summary.bounding_box(),
                summary.locator(".tag-pill:visible, .header-tags-more:visible").first.bounding_box(),
            )

        title_box, _, first_tag_box = measure(snapshot, "one-tag")
        expect(summary.locator(".tag-pill:visible")).to_have_count(1)
        assert first_tag_box is not None
        assert title_box is not None
        sparse_gap = first_tag_box["x"] - (title_box["x"] + title_box["width"])

        page.set_viewport_size({"width": 320, "height": 568})
        measure(snapshot, "narrow-one-tag")
        pill = summary.get_by_text(tags[0], exact=True)
        expect(pill).to_be_visible()
        expect(summary.locator(".header-tags-more")).to_be_hidden()
        summary.click()
        expect(page.locator(".header-tags .snapshot-variants-list").get_by_text(tags[0], exact=True)).to_be_visible()
        page.set_viewport_size({"width": 440, "height": 844})

        title_box, tags_box, first_tag_box = measure(busy_snapshot, "many-tags")
        row = page.locator(".header-page-metadata")
        gap = row.evaluate("el => parseFloat(getComputedStyle(el).columnGap)")
        assert sparse_gap <= gap + 1
        expect(summary.locator(".header-tags-more")).to_be_visible()
        assert tags_box is not None
        assert tags_box["width"] <= (require(row.bounding_box())["width"] - gap) * 0.4 + 1
        assert first_tag_box is not None and title_box is not None
        assert first_tag_box["x"] - (title_box["x"] + title_box["width"]) <= gap + 1
        browser.close()


@pytest.mark.parametrize(("plugin", "group"), [("screenshot", "images"), ("responses", "embedded_media")])
@pytest.mark.parametrize("declared", [True, False])
def test_discovery_keeps_one_card_per_plugin_in_its_stack(snapshot, client, plugin, group, declared):
    from archivebox.tests.conftest import WEB_TEST_HOST
    from lxml.html import fromstring

    snapshot.config = {**snapshot.config, "PERMISSIONS": "public"}
    snapshot.save(update_fields=["config"])
    directory = snapshot.output_dir / plugin
    directory.mkdir(parents=True, exist_ok=True)
    # A later scan may find a different tile or response for the same result.
    shutil.copyfile(IMAGE_FIXTURE, directory / "screenshot-1.png")
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin=plugin,
        hook_name=f"on_Snapshot__50_{plugin}.js",
        status=ArchiveResult.StatusChoices.SUCCEEDED,
        output_str="screenshot.png" if declared else "",
        output_files={"screenshot.png": {"size": IMAGE_FIXTURE.stat().st_size, "mimetype": "image/png"}} if declared else {},
    )
    cards = []
    for params in ({}, {"discover_outputs": "1"}):
        response = client.get(snapshot.get_absolute_url(), params, HTTP_HOST=WEB_TEST_HOST)
        assert response.status_code == 200
        cards.extend(fromstring(response.content).xpath(f'//*[@data-plugin-name="{plugin}"]/@data-output-group'))
    assert cards == [group]
