# ci-runner: hosted
# ci-workers: 1
# save_output starts an all-plugin capture once per pytest process.
"""The original URL and HTML export must select the same saved document."""

from archivebox.tests import streaming_content
import json

import pytest
from django.core.management import call_command

from archivebox.plugins.discovery import get_plugin_catalog, get_static_asset_bundle, get_snapshot_role_names
from archivebox.tests.test_original_domain import DOMAIN_HOST, saved_site as saved_site

pytestmark = pytest.mark.django_db(transaction=True)


def test_canonical_html_roles_cover_saved_page_and_article_producers():
    assert get_snapshot_role_names("html") == (
        "singlefile",
        "chrome_extension_singlefile",
        "dom",
        "wget",
        "responses",
        "readability",
        "defuddle",
        "mercury",
        "trafilatura",
    )


def test_canonical_html_uses_the_declared_file_order(client, saved_site):
    from archivebox.exports.snapshot_exports import captured_pages
    from archivebox.plugins.discovery import get_snapshot_canonical_html

    snapshot, output, body = saved_site[0]
    result = snapshot.archiveresult_set.get()
    # The same capture contains other HTML. Neither lexical order nor file
    # size identifies the main document. The producer knows its fallback.
    other = saved_site[1][1]
    selected = output.with_name("selected.html")
    selected.write_bytes(other.read_bytes())
    result.output_str = "dom/selected.html"
    result.output_files = {p.name: {"size": p.stat().st_size, "mimetype": "text/html"} for p in (output, selected)}
    result.save(update_fields=["output_str", "output_files"])
    assert list(get_snapshot_canonical_html(snapshot, [result])) == ["dom/selected.html", "dom/output.html"]
    assert captured_pages([snapshot])[0][3] == "dom/selected.html"
    assert b"New Links" in client.get("/", HTTP_HOST=DOMAIN_HOST).content
    selected.unlink()
    assert captured_pages([snapshot])[0][3] == "dom/output.html"
    assert client.get("/", HTTP_HOST=DOMAIN_HOST).status_code == 200
    assert output.read_bytes() == body


def test_saved_graph_orders_only_recorded_html(saved_site):
    from archivebox.plugins.discovery import get_snapshot_canonical_html

    snapshot, original, _ = saved_site[0]
    result = snapshot.archiveresult_set.get()
    other = original.with_name("selected.html")
    other.write_bytes(saved_site[1][1].read_bytes())
    alternative = original.with_name("alternative.html")
    alternative.write_bytes(saved_site[1][1].read_bytes())
    result.output_files = {p.name: {"size": p.stat().st_size, "mimetype": "text/html"} for p in (original, other, alternative)}
    # The hook can nominate a different document than output_str. Unrecorded
    # files, external URLs and malformed nodes must not displace it.
    node = {"@type": "MediaObject", "name": "html", "encodingFormat": "text/html", "position": 0}
    result.output_json = {
        "@context": "https://schema.org",
        "@graph": [
            None,
            {**node, "contentUrl": "../private.html"},
            {**node, "contentUrl": "missing.html"},
            {**node, "contentUrl": snapshot.url},
            {**node, "contentUrl": alternative.name, "position": 2},
            {**node, "contentUrl": other.name, "position": 1},
        ],
    }
    result.save(update_fields=["output_files", "output_json"])
    assert list(get_snapshot_canonical_html(snapshot, snapshot.archiveresult_set.all())) == ["dom/selected.html", "dom/alternative.html"]


def test_article_html_opens_in_the_file_browser():
    files = set(get_snapshot_role_names("files"))
    assert {"readability", "defuddle", "mercury", "trafilatura"} <= files
    assert files.isdisjoint({"dom", "singlefile", "wget", "mediawiki"})


def test_snapshot_bundle_is_declared_by_its_provider():
    declaration = get_plugin_catalog()["archivewebpage"].manifest["static_assets"]
    assert declaration["wacz"] == ["_static/ui.js", "_static/sw.js", "_static/sw-index.js", "_static/replay.html"]
    assert get_static_asset_bundle("wacz") == ("archivewebpage", tuple(declaration["wacz"]))
    assert get_static_asset_bundle("wacz", provider="archivewebpage") == ("archivewebpage", tuple(declaration["wacz"]))
    with pytest.raises(ValueError, match="No plugin provides"):
        get_static_asset_bundle("wacz", provider="singlefile")
    with pytest.raises(ValueError, match="Unknown static asset provider"):
        get_static_asset_bundle("wacz", provider="nonexistent")


@pytest.mark.parametrize("plugin", ["chrome_extension_singlefile", "mercury", "trafilatura"])
def test_original_domain_and_export_use_declared_saved_outputs(client, saved_site, tmp_path, plugin):
    # Existing captures remain usable when only a legacy or article output exists.
    for snapshot, original, body in saved_site:
        output = snapshot.output_dir / plugin / "content.html"
        output.parent.mkdir(parents=True, exist_ok=True)
        original.rename(output)
        result = snapshot.archiveresult_set.get()
        result.plugin = plugin
        result.output_str = f"{plugin}/content.html"
        result.output_files = {"content.html": {"size": len(body), "mimetype": "text/html"}}
        result.save(update_fields=["plugin", "output_str", "output_files"])
    response = client.get("/newest", HTTP_HOST=DOMAIN_HOST)
    assert response.status_code == 200
    assert b"New Links" in response.content
    destination = tmp_path / "export"
    call_command("site_export", query="domain=news.ycombinator.com", format="html", destination=str(destination))
    pages = json.loads((destination / "pages.json").read_text())
    assert len(pages) == len(saved_site)
    assert all(f"/{plugin}/content.html" in page["path"] for page in pages)
    for snapshot, _original, body in saved_site:
        assert (snapshot.output_dir / plugin / "content.html").read_bytes() == body
        if plugin in get_snapshot_role_names("files"):
            folder = destination / snapshot.static_archive_path
            assert f"{plugin}/index.html#browse_mode=preview&amp;browse_focus=content.html" in (folder / "index.html").read_text()
            assert 'data-name="content.html"' in (folder / plugin / "index.html").read_text()


def test_wget_mirror_resources_use_native_snapshot(admin_client, crawl, httpserver, tmp_path):
    import os
    from urllib.parse import urlsplit

    from abx_plugins.plugins.base.testing import install_required_binary_from_config, run_hook_and_parse
    from django.test import Client

    from archivebox.core.models import Snapshot
    from archivebox.core.routes_util import build_snapshot_url, get_admin_host

    body = b"body { color: rebeccapurple; }"
    httpserver.expect_request("/").respond_with_data(
        '<html><head><link rel="stylesheet" href="/style.css"></head><body>Saved</body></html>',
        content_type="text/html",
    )
    httpserver.expect_request("/style.css").respond_with_data(body, content_type="text/css")
    plugin = get_plugin_catalog()["wget"]
    binary = install_required_binary_from_config(plugin.path, "wget")
    snapshot = Snapshot.objects.create(url=httpserver.url_for("/"), crawl=crawl, permissions="public", output_size=1)
    snapshot.output_dir.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "SNAP_DIR": str(snapshot.output_dir), "WGET_BINARY": str(binary.loaded_abspath), "WGET_WARC_ENABLED": "False"}
    code, record, stderr = run_hook_and_parse(next(plugin.path.glob("on_Snapshot__*_wget.*")), snapshot.url, None, cwd=tmp_path, env=env)
    assert record is not None
    assert code == 0 and record["status"] == "succeeded", stderr
    css = next((snapshot.output_dir / "wget").rglob("style.css"))
    assert css.read_bytes() == body
    target = urlsplit(build_snapshot_url(str(snapshot.pk), "style.css"))
    # Local captures are private, so obtain the same snapshot grant as the viewer.
    assert snapshot.permissions == "private"
    grant = admin_client.get(
        f"/admin/core/snapshot/auth/?snapshot={snapshot.pk}&next={target.path}",
        HTTP_HOST=get_admin_host(),
    )
    assert grant.status_code == 302
    approved = urlsplit(grant["Location"])
    client = Client()
    assert client.get(f"{approved.path}?{approved.query}", HTTP_HOST=approved.netloc).status_code == 302
    response = client.get(target.path, HTTP_HOST=target.netloc)
    assert response.status_code == 200, (response.status_code, record, css)
    assert b"".join(streaming_content(response)) == body
    assert css.read_bytes() == body


@pytest.mark.parametrize("loop", [False, True])
def test_output_root_symlink_cannot_escape_snapshot(client, saved_site, tmp_path, loop):
    from urllib.parse import urlsplit
    from archivebox.core.routes_util import build_snapshot_url

    snapshot = saved_site[0][0]
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("Outside snapshot")
    responses = snapshot.output_dir / "responses"
    responses.mkdir()
    (responses / "news.ycombinator.com").symlink_to("news.ycombinator.com" if loop else outside, target_is_directory=True)
    target = urlsplit(build_snapshot_url(str(snapshot.pk), "secret.txt"))
    response = client.get(target.path, HTTP_HOST=target.netloc)
    assert response.status_code == 404
    assert (outside / "secret.txt").read_text() == "Outside snapshot"


@pytest.mark.parametrize("mode", ["safe-onedomain-nojsreplay", "safe-subdomains-fullreplay"])
def test_file_browser_selection_and_previewer_urls(snapshot, client, mode):
    from functools import partial
    from urllib.parse import parse_qs, urlsplit

    from archivebox.core.routes_util import build_snapshot_detail_url, build_snapshot_files_url
    from archivebox.tests.conftest import set_machine_config
    from archivebox.tests.test_snapshot_output_stacks import save_output

    set_machine_config(BASE_URL="http://archivebox.localhost:5797", SERVER_SECURITY_MODE=mode)
    snapshot.config = {**snapshot.config, "PERMISSIONS": "public"}
    snapshot.save(update_fields=["config"])
    save_output(snapshot, "readability", extra_files=("content.txt",))
    save_output(snapshot, "defuddle")
    files_url = partial(
        build_snapshot_files_url,
        str(snapshot.pk),
        browse_mode="split",
        browse_paths=("readability/content.html", "defuddle/"),
        browse_filter="content #1 & 2",
        browse_focus="readability/content.html",
        previewer="source",
        previewer_params={"highlight": "0", "lineno": "96"},
    )
    direct = urlsplit(files_url())
    detail = build_snapshot_detail_url(snapshot) + "?header=collapsed"
    embedded = urlsplit(files_url(detail_url=detail))
    assert embedded.query == "header=collapsed"
    assert embedded.fragment == "?" + direct.query
    query = parse_qs(direct.query)
    assert query["browse_path"] == ["readability/content.html", "defuddle/"]
    assert query["browse_focus"] == ["readability/content.html"]
    assert query["browse_filter"] == ["content #1 & 2"]
    assert query["previewer_highlight"] == ["0"]
    assert query["previewer_lineno"] == ["96"]
    response = client.get(direct.path + "?" + direct.query, HTTP_HOST=direct.netloc)
    assert response.status_code == 200
    assert b"readability/content.html" in response.content
    assert b"defuddle/content.html" in response.content
    assert b"readability/content.txt" not in response.content
    options = client.get(direct.path + "readability/content.html?preview=options", HTTP_HOST=direct.netloc)
    assert options.status_code == 200
    assert [item["name"] for item in options.json()] == ["article", "source"]
