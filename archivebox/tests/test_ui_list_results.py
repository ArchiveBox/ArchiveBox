# ci-runner: hosted
# ci-workers: 1
# save_output starts an all-plugin capture once per pytest process.
"""Snapshot list pages render every result link from value rows, shipping only the manifests they link from.

The fixture collection mirrors production shapes: wget/responses manifests with
thousands of entries, a responses result whose output_str names a directory (so
its link comes from the manifest fallback), a legacy root-relative singlefile,
a plugin with two hooks, a screenshot without a usable file (so the thumbnail
falls back to the next candidate) and failed/queued rows with large manifests.
Plugin icons use stored success/size and canonical card anchors. Favicons,
thumbnail selection and exact shared-file sizes still use full model metadata.
"""

from archivebox.tests import require
import re
import json
from datetime import timedelta
from html import unescape

import pytest
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from lxml.html import fromstring, tostring

from archivebox.core.models import ArchiveResult, Snapshot
from archivebox.core.routes_util import build_snapshot_detail_path
from archivebox.crawls.models import Crawl
from archivebox.plugins.discovery import (
    get_plugin_icon,
    get_plugin_icon_sprite,
    get_plugin_list_icon,
    get_plugin_name,
    get_snapshot_role_names,
    get_snapshot_thumbnail_image_names,
)
from archivebox.plugins.output_groups import plugin_icon_is_hidden, plugin_output_sizes, snapshot_thumbnail_result
from archivebox.tests.conftest import ADMIN_TEST_HOST, WEB_TEST_HOST, set_machine_config

pytestmark = pytest.mark.django_db

BIG_MANIFEST_ENTRIES = 3000


def test_icon_existence_query_matches_stored_manifest_entries(list_collection):
    from archivebox.core.list_results_util import _HasSavedOutput

    snapshot = list_collection[0]
    cases = [
        {},
        {"stdout.log": {}},
        {"hook.SH": {}, "hook.pid": {}},
        {"hook.sh": {"message": 'commas, braces }{ and \\" quotes'}, "source.py": {}},
        {"bad.json": None, "array.json": [], "number": 42, "bool": True},
        {'escaped"name.json': {}, "later.log": {}},
        {"é.json": {}},
        {"only.log/": {}},
        {"file.log.gz": {}},
        {"stdout.log": {"body": "x" * 9000}, "after.txt": {}},
        {"stdout.log": {"body": "x" * 9000}},
        {"first.py": {}, **{f"later/{i}.json": {"size": i} for i in range(BIG_MANIFEST_ENTRIES)}},
    ]
    for index, files in enumerate(cases):
        ArchiveResult.objects.create(snapshot=snapshot, plugin="manifest_check", hook_name=str(index), output_files=files)
    rows = ArchiveResult.objects.filter(snapshot=snapshot).values_list("output_files", _HasSavedOutput("output_files"))
    if connection.vendor == "sqlite" and connection.get_database_version() >= (3, 43):
        assert "archivebox_saved_output_prefix" in str(rows.query)
    for files, actual in rows:
        expected = (
            None
            if not files
            else any(isinstance(value, dict) and not key.lower().endswith((".pid", ".log", ".sh")) for key, value in files.items())
        )
        assert actual == expected
    if connection.vendor == "sqlite":
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT archivebox_has_saved_output(output_files), CASE WHEN output_files = '{}' THEN NULL ELSE EXISTS ("
                "SELECT 1 FROM json_each(output_files) AS files WHERE files.type = 'object' "
                "AND LOWER(files.key) NOT LIKE %s AND LOWER(files.key) NOT LIKE %s AND LOWER(files.key) NOT LIKE %s) END "
                "FROM core_archiveresult WHERE snapshot_id = %s",
                ["%.pid", "%.log", "%.sh", snapshot.pk.hex],
            )
            values = cursor.fetchall()
        assert len(values) >= len(cases)
        assert all(actual == expected for actual, expected in values)


@pytest.mark.parametrize("language", ["en", "fr", "de"])
def test_admin_action_checkbox_matches_native_widget(snapshot, language):
    from django.contrib.admin import ModelAdmin, AdminSite
    from django.utils.translation import override
    from archivebox.core.admin_snapshots import SnapshotAdmin

    snapshot.title = 'Quotes " & <tags> and café'
    snapshot.url = 'https://example.com/?q="&x=<x>'
    site = AdminSite()
    with override(language):
        expected = str(ModelAdmin(Snapshot, site).action_checkbox(snapshot))
        actual = str(SnapshotAdmin(Snapshot, site).action_checkbox(snapshot))
    assert actual == expected


@override_settings(PUBLIC_INDEX=True)
def test_thumbnail_query_selects_explicit_file_without_transferring_other_assets(client, list_collection):
    snapshot = list_collection[0]
    result = snapshot.archiveresult_set.get(plugin="responses")
    result.output_str = "responses/all/20261012T000001__GET__article.html"
    result.save(update_fields=["output_str"])
    expected, card_id, sizes = _expected_links(snapshot)
    with CaptureQueriesContext(connection) as captured:
        response = client.get("/public/", HTTP_HOST=WEB_TEST_HOST)
    assert response.status_code == 200
    row = _row(response.content.decode(), f"/{snapshot.archive_path_from_db}")
    assert _rendered_fragments(row) == expected
    assert f"_card/{card_id}" in row
    manifest = _manifests_shipped(captured.captured_queries)[("responses", "succeeded")]
    assert json.loads(manifest) == {
        "all/20261012T000001__GET__article.html": result.output_files["all/20261012T000001__GET__article.html"],
    }
    assert sizes["responses"] == result.output_size


@pytest.mark.parametrize(
    ("output", "files"),
    [
        ("responses/", {"responses/": {"root_relative": True}, "index.html": {"size": 2}}),
        ("responses/README", {"README": {"size": 1, "root_relative": True}, "index.html": {"size": 2}}),
        ("\u2003responses/README\u2003", {"README": {"size": 1}, "index.html": {"size": 2}}),
        ("responses/index.html", {"responses/index.html": {"size": 1, "root_relative": True}, "index.html": {"size": 2}}),
        ("README", {"responses/README": {"size": 1}}),
        ("responses/missing.pdf", {"source.py": {"size": 1}}),
        ("responses/legacy.pdf", {}),
        ("directory", {"a/INDEX.HTML/": {"size": 1}, "index.html": {"size": 2}}),
        ("directory", {"docs/é.html": {"size": 2}, "tie.html": {"size": 2}}),
        ("directory", {"first.pdf": {"size": "4"}, "last.pdf": {"size": 5}}),
        ("responses/../private.txt", {"../private.txt": {"size": 1}, "index.html": {"size": 2}}),
        ("directory", {"index.html": None, "index.pdf": {"size": 1}}),
        ('responses/a"b.html', {'a"b.html': {"size": 1}, "index.html": {"size": 2}}),
    ],
)
def test_thumbnail_projection_preserves_path_resolution(snapshot, output, files):
    from archivebox.core.list_results_util import load_snapshot_list_results

    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="responses",
        status="succeeded",
        output_str=output,
        output_files=files,
        output_size=10,
    )
    result.refresh_from_db()
    expected = ArchiveResult.resolve_embed_path("responses", output, result.output_files)
    summary = load_snapshot_list_results([snapshot])[snapshot.pk]
    assert summary.results[0].id == str(result.pk)
    assert summary.results[0].embed_path() == expected
    assert summary.output_sizes == {"responses": 10}


def test_thumbnail_projection_keeps_the_registered_file(list_collection):
    from archivebox.core.list_results_util import load_snapshot_list_results
    from archivebox.plugins.discovery import get_snapshot_role_outputs

    snapshot = list_collection[0]
    result = snapshot.archiveresult_set.get(plugin="responses")
    document = "all/20261012T000001__GET__article.html"
    cover = "all/20261012T000000__GET__1.png"
    result.output_str = f"responses/{document}"
    result.output_json = {
        "@context": "https://schema.org",
        "@graph": [None, {"@type": "CreativeWork", "name": "thumbnail", "position": 0, "contentUrl": cover}],
    }
    result.save(update_fields=["output_str", "output_json"])
    summary = load_snapshot_list_results([snapshot])[snapshot.pk]
    row, path = next((row, path) for row, path in get_snapshot_role_outputs(summary.results, "thumbnail") if path)
    assert row.id == str(result.id)
    assert path == f"responses/{cover}"
    assert set(row.output_file_map()) == {document, cover}


def test_thumbnail_projection_keeps_shared_file_sizes(list_collection):
    from archivebox.core.list_results_util import load_snapshot_list_results

    snapshot = list_collection[0]
    first = snapshot.archiveresult_set.get(plugin="responses")
    first.output_str = "responses/all/20261012T000001__GET__article.html"
    first.save(update_fields=["output_str"])
    _result(
        snapshot,
        "responses",
        hook="99",
        output_str="responses/new.html",
        output_files={"new.html": {"size": 50}, **first.output_files},
    )
    summary = load_snapshot_list_results([snapshot])[snapshot.pk]
    assert summary.output_sizes["responses"] == first.output_size + 50
    assert all(
        len(json.loads(require(row.output_files_json))) >= BIG_MANIFEST_ENTRIES for row in summary.results if row.plugin == "responses"
    )


@pytest.mark.parametrize("plugin", ["git", "wget", "liteparse", "headers", "dns", "hashes"])
def test_plugin_icons_need_no_manifest(client, admin_user, list_collection, plugin):
    snapshot = list_collection[0]
    snapshot.archiveresult_set.filter(plugin=plugin).delete()
    result = _result(
        snapshot,
        plugin,
        output_str=plugin,
        output_files={f"repo/src/{i}.py": {"size": 100} for i in range(BIG_MANIFEST_ENTRIES)},
    )
    client.force_login(admin_user)
    url = reverse("admin:core_snapshot_changelist")
    assert client.get(url, HTTP_HOST=ADMIN_TEST_HOST).status_code == 200
    with CaptureQueriesContext(connection) as captured:
        response = client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    row = _row(response.content.decode(), f'value="{snapshot.pk}"')
    assert _rendered_fragments(row)[plugin] == f"#{plugin}"
    assert _manifests_shipped(captured.captured_queries)[(plugin, "succeeded")] is None
    assert result.output_size == BIG_MANIFEST_ENTRIES * 100
    result.status = "failed"
    result.save(update_fields=["status"])
    response = client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
    assert plugin not in _rendered_fragments(_row(response.content.decode(), f'value="{snapshot.pk}"'))


@override_settings(PUBLIC_INDEX=True)
@pytest.mark.parametrize("listing", ["/public/", "/admin/core/snapshot/"])
def test_public_icon_retains_legacy_output_without_stored_size(client, admin_user, list_collection, listing):
    snapshot = list_collection[0]
    result = snapshot.archiveresult_set.get(plugin="singlefile")
    ArchiveResult.objects.filter(pk=result.pk).update(output_size=0)
    if listing.startswith("/admin/"):
        client.force_login(admin_user)
    response = client.get(listing, HTTP_HOST=ADMIN_TEST_HOST if listing.startswith("/admin/") else WEB_TEST_HOST)
    assert response.status_code == 200
    row = _row(response.content.decode(), f"/{snapshot.archive_path_from_db}")
    assert _rendered_fragments(row)["singlefile"] == "#singlefile"


@pytest.mark.parametrize(
    ("output", "files", "visible"),
    [
        ("1 screencast frames (0 kept)", {"hook.sh": {"size": 199}}, False),
        ("1kb text indexed", {"hook.sh": {"size": 100}, "stdout.log": {"size": 80}, "hook.pid": {"size": 6}}, False),
        ("/old/archive/git", {"saved.mp3": {"size": 100}}, False),
        ("git", {"hook.sh": {"size": 100}, "repo/source.py": {"size": 100}}, True),
        ("git/legacy.html", {}, True),
    ],
)
def test_icon_availability_excludes_hook_artifacts_and_invalid_paths(client, admin_user, list_collection, output, files, visible):
    snapshot = list_collection[0]
    snapshot.archiveresult_set.filter(plugin="git").delete()
    result = _result(snapshot, "git", output_str=output, output_files=files)
    ArchiveResult.objects.filter(pk=result.pk).update(output_size=200)
    client.force_login(admin_user)
    url = reverse("admin:core_snapshot_changelist")
    assert client.get(url, HTTP_HOST=ADMIN_TEST_HOST).status_code == 200
    with CaptureQueriesContext(connection) as captured:
        response = client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
    row = _row(response.content.decode(), f'value="{snapshot.pk}"')
    assert ("git" in _rendered_fragments(row)) == visible
    assert _manifests_shipped(captured.captured_queries)[("git", "succeeded")] is None


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("public", [False, True])
def test_plugin_icon_anchors_open_the_same_previews(snapshot, live_server, browser_runtime, admin_user, public, tmp_path):
    from urllib.parse import urlsplit

    from playwright.sync_api import expect, sync_playwright

    from archivebox.tests.test_snapshot_output_stacks import save_output

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}", PUBLIC_INDEX=True)
    snapshot.permissions = "public"
    snapshot.status = "sealed"
    snapshot.save()
    results = [save_output(snapshot, plugin) for plugin in ("git", "headers", "singlefile", "wget")]
    results.append(save_output(snapshot, "readability", filename="replacement.html"))
    # Migrated captures still need working preview links before a byte count
    # has been populated. Keep the real file and manifest in this browser flow.
    ArchiveResult.objects.filter(snapshot=snapshot, plugin="singlefile").update(output_size=0)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=[*browser_runtime["chrome_args"], "--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
        )
        try:
            page = browser.new_page(viewport={"width": 1920, "height": 1080})
            listing = (
                f"http://web.archivebox.localhost:{port}/public/"
                if public
                else f"http://admin.archivebox.localhost:{port}/admin/core/snapshot/"
            )
            if not public:
                page.goto(f"http://admin.archivebox.localhost:{port}/admin/login/?next=/admin/core/snapshot/")
                page.locator('[name="username"]').fill(admin_user.username)
                page.locator('[name="password"]').fill("testpassword")
                page.get_by_role("button", name="Log in", exact=True).click()
                checkbox = page.locator("#result_list input.action-select")
                checkbox.check()
                expect(checkbox).to_be_checked()
                checkbox.uncheck()
                page.locator("#action-toggle").check()
                expect(checkbox).to_be_checked()
                page.locator("#action-toggle").uncheck()
                expect(checkbox).not_to_be_checked()
            for result in results:
                page.goto(listing)
                pile = page.locator(f"""[data-files-icons*='"{result.plugin}"']""")
                pile.locator(".files-icon-pile-top").hover()
                if result.plugin == "singlefile":
                    page.screenshot(path=str(tmp_path / f"{'public' if public else 'admin'}-singlefile-icons.png"))
                pile.locator(f".files-icon-pile-popup .files-icon-plugin--{result.plugin}").click()
                expect(page.locator(f'.selected-card[data-plugin-name="{result.plugin}"]')).to_have_count(1)
                frame = page.locator("#main-frame")
                expect(frame).to_have_attribute("src", re.compile(r"^(?!about:blank$).+"))
                card_src = frame.get_attribute("src")
                assert urlsplit(page.url).fragment == result.plugin
                page.goto(page.url.split("#")[0] + "#" + result.embed_path())
                expect(frame).to_have_attribute("src", card_src)

            if public:
                return

            plain = browser.new_page(java_script_enabled=False, viewport={"width": 1920, "height": 1080})
            plain.goto(f"http://admin.archivebox.localhost:{port}/admin/login/?next=/admin/core/snapshot/")
            plain.locator('[name="username"]').fill(admin_user.username)
            plain.locator('[name="password"]').fill("testpassword")
            plain.get_by_role("button", name="Log in", exact=True).click()
            cover = plain.locator(".files-icon-pile-cover.files-icon-plugin--git")
            icon = cover.locator(":scope > img.abx-output-icon--git")
            expect(icon).to_have_attribute("src", re.compile(r"/static/plugin-icons/git/[a-f0-9]{20}\.svg$"))
            expect(icon).to_have_js_property("complete", True)
            assert icon.evaluate("image => image.complete && image.naturalWidth > 0")
            assert "CC BY 3.0" in plain.locator("#abx-file-icon-git").inner_html()
            plain.set_viewport_size({"width": 390, "height": 844})
            expect(cover).to_be_hidden()
            plain.set_viewport_size({"width": 1920, "height": 1080})
            cover.click()
            expect(plain).to_have_url(re.compile(re.escape(snapshot.get_absolute_url()) + "#git$"))
        finally:
            browser.close()


@pytest.mark.parametrize("plugin", ["archivedotorg", "opendataloader", "chrome"])
def test_branded_icon_namespace_does_not_duplicate_artwork_per_row(plugin):
    original = fromstring(str(get_plugin_icon(plugin))).find("svg")
    icon = fromstring(str(get_plugin_list_icon(plugin)))
    assert icon.xpath(f'.//use[@href="#abx-icon-{plugin}"]')
    symbol = fromstring(str(get_plugin_icon_sprite([plugin]))).find("symbol")
    assert symbol is not None
    # Keep the original paths, colors and embedded image data exactly intact.
    assert [tostring(child) for child in symbol] == [tostring(child) for child in original]
    assert symbol.get("viewbox") == original.get("viewbox")
    assert symbol.get("fill") == original.get("fill")


def _result(snapshot, plugin, status: str = ArchiveResult.StatusChoices.SUCCEEDED, *, hook="50", output_str="", output_files=None):
    output_files = output_files or {}
    return ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin=plugin,
        hook_name=f"on_Snapshot__{hook}_{plugin}.py",
        status=status,
        output_str=output_str,
        output_files=output_files,
        output_size=sum(int(metadata.get("size") or 0) for metadata in output_files.values()),
    )


@pytest.fixture
def list_collection(admin_user, db):
    crawl = Crawl.objects.create(urls="https://sqlite.org", created_by=admin_user, config={"PERMISSIONS": "public"})
    sealed = Snapshot.objects.create(
        url="https://sqlite.org/article",
        title="Sealed list row",
        crawl=crawl,
        status=Snapshot.StatusChoices.SEALED,
    )
    _result(
        sealed,
        "wget",
        output_str="wget/sqlite.org/article.html",
        output_files={
            "sqlite.org/article.html": {"size": 5000, "mimetype": "text/html"},
            **{f"sqlite.org/assets/{index}.js": {"size": index, "mimetype": "text/javascript"} for index in range(BIG_MANIFEST_ENTRIES)},
        },
    )
    _result(
        sealed,
        "responses",
        hook="24",
        output_str="responses/sqlite.org/article",
        output_files={
            **{
                f"all/20261012T000000__GET__{index}.png": {"size": 900 + index, "mimetype": "image/png"}
                for index in range(BIG_MANIFEST_ENTRIES)
            },
            "all/20261012T000001__GET__article.html": {"size": 7000, "mimetype": "text/html"},
            "all/20261012T000002__GET__tie.html": {"size": 7000, "mimetype": "text/html"},
        },
    )
    _result(sealed, "singlefile", output_str="singlefile.html", output_files={"singlefile.html": {"size": 3000, "root_relative": True}})
    _result(sealed, "chrome", hook="01", output_files={"browser.json": {"size": 40}})
    _result(sealed, "chrome", hook="02", output_str="navigated", output_files={"navigation.json": {"size": 60}})
    _result(sealed, "favicon", output_str="favicon/favicon.ico", output_files={"favicon.ico": {"size": 300}})
    # No usable file: the thumbnail must fall back to the next card candidate.
    _result(sealed, "screenshot", output_str="Chrome crashed")
    _result(sealed, "hashes", output_str="3 files hashed", output_files={"hashes.json": {"size": 80}})
    _result(
        sealed,
        "title",
        ArchiveResult.StatusChoices.FAILED,
        output_str="Timed out",
        output_files={f"partial/{index}.txt": {"size": index} for index in range(BIG_MANIFEST_ENTRIES)},
    )
    _result(sealed, "git", ArchiveResult.StatusChoices.QUEUED)

    started = Snapshot.objects.create(
        url="https://sqlite.org/live",
        title="Started list row",
        crawl=crawl,
        status=Snapshot.StatusChoices.STARTED,
    )
    _result(started, "screenshot", output_str="screenshot/screenshot.png", output_files={"screenshot.png": {"size": 2048}})
    _result(started, "dom", output_str="dom/output.html", output_files={"output.html": {"size": 512}})
    _result(started, "wget", ArchiveResult.StatusChoices.STARTED)
    return [sealed, started]


def _expected_links(snapshot):
    """Icon fragments, thumbnail card id and sizes, from full model instances."""
    results = list(snapshot.archiveresult_set.exclude(plugin="").order_by("plugin", "id"))
    first_succeeded: dict[str, ArchiveResult] = {}
    for result in results:
        if result.status == ArchiveResult.StatusChoices.SUCCEEDED:
            first_succeeded.setdefault(result.plugin, result)
    fragments = {}
    for plugin, result in first_succeeded.items():
        if plugin_icon_is_hidden(plugin) or not str(get_plugin_icon(plugin)).strip() or not result.output_size:
            continue
        fragments[plugin] = build_snapshot_detail_path("", output_path=get_plugin_name(plugin), prefix="")
    card = snapshot_thumbnail_result(results)
    return fragments, (str(card.id) if card else None), plugin_output_sizes(results)


def _rendered_fragments(row_html):
    """Every icon destination in a row, including deferred admin popups."""
    piles = fromstring(row_html).find_class("files-icon-pile")
    if any(pile.get("data-files-icons") is not None for pile in piles):
        return dict(
            (item, build_snapshot_detail_path("", output_path=get_plugin_name(item), prefix="")) if isinstance(item, str) else item
            for pile in piles
            for item in json.loads(pile.get("data-files-icons"))
        )
    fragments = {}
    for href, plugin in re.findall(r'<a href="([^"]*)" class="[^"]*files-icon-plugin--([a-z0-9_]+)', row_html):
        fragment = "#" + unescape(href).split("#", 1)[1]
        assert fragments.setdefault(plugin, fragment) == fragment
    return fragments


def _row(html, marker):
    return next(row for row in re.findall(r"<tr\b.*?</tr>", html, re.S) if marker in row)


def assert_folder_visibility_query(sql):
    # Media folders inspect manifests inside EXISTS. Verify the actual result
    # shape so even an aliased manifest or result body cannot ride along.
    assert "EXISTS" in sql and "output_str" not in sql
    with connection.cursor() as cursor:
        cursor.execute(sql)
        assert [column[0] for column in cursor.description] == ["pk", "matches"]
        rows = cursor.fetchall()
        assert rows and all(matches in (0, 1) for _, matches in rows)


def _manifests_shipped(captured_queries):
    """Re-run the page's one ArchiveResult query: {(plugin, status): manifest JSON it returned}."""
    result_queries = [query["sql"] for query in captured_queries if 'FROM "core_archiveresult"' in query["sql"]]
    # Public smart folders check plugin membership with EXISTS. Verify that
    # the sidebar cannot transfer manifests alongside the one card query.
    probes = [sql for sql in result_queries if sql.startswith('SELECT "core_folder".')]
    assert len(probes) <= 1
    for sql in probes:
        assert_folder_visibility_query(sql)
    result_queries = [sql for sql in result_queries if sql not in probes]
    assert len(result_queries) == 1, "icons, sizes, favicons, thumbnails and progress must share one ArchiveResult query"
    with connection.cursor() as cursor:
        cursor.execute(result_queries[0])
        rows = cursor.fetchall()
        if connection.vendor == "sqlite":
            # The optimized transfer batches real rows per snapshot. Check the
            # complete batches, including unchanged manifest projection rules.
            batches = [(snapshot_id, json.loads(batch)) for snapshot_id, batch in rows]
            assert len(batches) == len({snapshot_id for snapshot_id, _ in batches})
            assert all(batch and all(len(row) == 9 for row in batch) for _, batch in batches)
            rows = [(snapshot_id, *row) for snapshot_id, batch in batches for row in batch]
            owners = ArchiveResult.objects.filter(pk__in=[row[1] for row in rows]).values_list("id", "snapshot_id", "hook_name")
            assert {row[1]: (row[0], row[8]) for row in rows} == {pk.hex: (owner.hex, hook) for pk, owner, hook in owners}
        # values_list order: snapshot_id, id, plugin, status, output_size, output_str, output_files
        return {(row[2], row[3]): row[6] for row in rows}


def _assert_only_linkable_manifests_shipped(captured_queries, *, images_only=False):
    shipped = _manifests_shipped(captured_queries)
    card_plugins = set(get_snapshot_thumbnail_image_names(screenshots_only=True) if images_only else get_snapshot_role_names("thumbnail"))
    for (plugin, status), manifest in shipped.items():
        linkable = (
            (status == ArchiveResult.StatusChoices.SUCCEEDED and plugin in get_snapshot_role_names("list_icon"))
            or plugin in card_plugins
            or plugin == "chrome"
        )
        assert (manifest is not None) == linkable, (plugin, status)
    # The failed hook's 3,000-entry manifest is never transferred or decoded.
    assert shipped[("title", ArchiveResult.StatusChoices.FAILED)] is None
    assert shipped[("git", ArchiveResult.StatusChoices.QUEUED)] is None


def _assert_icons_drawn_from_one_sprite(html):
    """Row icons <use> symbols that the page defines exactly once (see get_plugin_list_icon)."""
    used = set(re.findall(r'<use href="#(abx-icon-[a-z0-9_]+)">', html))
    defined = re.findall(r'<symbol id="(abx-icon-[a-z0-9_]+)"', html)
    assert used, "list rows should draw their icons from the page sprite"
    assert len(defined) == len(set(defined)), "the icon sprite must be emitted once per page"
    assert used <= set(defined)
    assert html.index("<symbol ") < html.index("<use href=")


def _assert_hook_progress(container):
    (bar,) = container.xpath(".//progress")
    assert (bar.get("value"), bar.get("max"), bar.get("title")) == ("2", "3", "2/3")
    assert not container.find_class("snapshot-progress-spinner")
    assert "2/3" not in container.text_content()


@pytest.mark.django_db(transaction=True)
def test_live_status_and_counts_match_on_desktop_and_phone(live_server, browser_runtime, admin_user, list_collection):
    from urllib.parse import urlsplit
    from playwright.sync_api import expect, sync_playwright

    # A rounded "50 MB" label alone cannot tell us which side of the
    # admin threshold the stored size is on.
    sealed, started = list_collection
    Snapshot.objects.filter(pk=sealed.pk).update(output_size=50 * 1024**2 + 1)
    Snapshot.objects.filter(pk=started.pk).update(output_size=50 * 1024**2)
    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}", PUBLIC_INDEX=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        public = browser.new_page()
        admin = browser.new_page()
        with public.expect_response(lambda response: "/progress.json?rows=" in response.url) as progress:
            public.goto(f"http://web.archivebox.localhost:{port}/public/")
        assert progress.value.ok
        admin.goto(f"http://admin.archivebox.localhost:{port}/admin/login/?next=/admin/core/snapshot/")
        admin.locator("[name=username]").fill(admin_user.username)
        admin.locator("[name=password]").fill("testpassword")
        admin.get_by_role("button", name="Log in", exact=True).click()
        for width in (1440, 390):
            dimensions = []
            for page in (admin, public):
                page.set_viewport_size({"width": width, "height": 800})
                bar = page.locator("#result_list .field-status_with_progress progress")
                expect(bar).to_be_visible()
                expect(bar).to_have_attribute("title", "2/3")
                dimensions.append(bar.evaluate("el => [el.offsetWidth, el.offsetHeight]"))
                counter = page.locator(".action-match-count-static" if width == 1440 else "[data-mobile-count]")
                expect(counter).to_be_visible()
                expect(counter).to_have_text("2")
                if width == 1440:
                    for snapshot, weight in ((started, "400"), (sealed, "700")):
                        size = page.locator(f'tr[data-snapshot-id="{snapshot.pk}"] .field-size_with_stats')
                        amount = size.locator("a b" if snapshot == sealed else "a")
                        expect(amount).to_have_css("font-weight", weight)
                        expect(size.locator("small")).to_be_visible()
                        expect(size.locator("small")).to_have_css("font-weight", "400")
                        expect(size.locator("small")).to_have_css("font-size", "10px")
            assert dimensions[0] == dimensions[1]
        empty_text = []
        for page in (admin, public):
            page.set_viewport_size({"width": 1440, "height": 800})
            editor = page.locator("#changelist-search .query")
            editor.fill("domain:arxiv.org")
            editor.press("Enter")
            expect(page.locator(".library-empty h2")).to_be_visible()
            expect(page.locator("#result_list")).to_have_count(0)
            expect(page.locator(".action-match-count-static")).to_have_text("0")
            # Staff may also have plugin actions below the common empty state.
            empty = page.locator(".library-empty")
            empty_text.append(empty.locator(":scope > h2, :scope > p, :scope > a[href]").all_inner_texts()[:3])
            assert len(empty_text[-1]) == 3
            if page == public:
                expect(empty.locator('[href*="/admin/"]')).to_have_count(0)
            editor.fill("domain:sqlite.org")
            editor.press("Enter")
            expect(page.locator("#result_list tr[data-snapshot-id]")).to_have_count(2)
            expect(page.locator(".library-empty")).to_have_count(0)
        assert empty_text[0] == empty_text[1]
        # The tablet toolbar leaves space for the admin view selector. On the
        # public list the sidebar switcher must occupy that slot and work.
        public.set_viewport_size({"width": 850, "height": 800})
        toggle = public.locator(".snapshot-mobile-mode")
        expect(toggle.locator("svg")).to_be_visible()
        toggle_box = toggle.bounding_box()
        root_box = public.locator(".library-root-link").bounding_box()
        assert toggle_box is not None and root_box is not None
        assert toggle_box["x"] < root_box["x"]
        toggle.click()
        expect(public.locator("#library-mode-menu")).to_be_visible()
        browser.close()


@override_settings(PUBLIC_INDEX=True)
def test_snapshot_rows_share_columns_without_public_admin_controls(client, admin_user, list_collection):
    public = fromstring(client.get("/public/", HTTP_HOST=WEB_TEST_HOST).content.decode()).get_element_by_id("result_list")
    client.force_login(admin_user)
    admin = fromstring(client.get(reverse("admin:core_snapshot_changelist"), HTTP_HOST=ADMIN_TEST_HOST).content.decode()).get_element_by_id(
        "result_list",
    )
    headers = [th.text_content().strip() for th in public.xpath("./thead/tr/th")]
    assert headers == ["Date", "Preview", "Title", "Tags", "Status", "Files Saved", "Size"]
    assert headers == [th.text_content().strip() for th in admin.xpath("./thead/tr/th/div[@class='text']")][-7:]
    assert public.xpath("./tbody/tr/@data-snapshot-id") == admin.xpath("./tbody/tr/@data-snapshot-id")
    for snapshot in list_collection:
        selector = f"./tbody/tr[@data-snapshot-id='{snapshot.pk}']"
        (row,) = public.xpath(selector)
        (editable,) = admin.xpath(selector)
        assert [cell.attrib["class"].split()[0] for cell in row] == [cell.attrib["class"] for cell in editable][-7:]
        for field in ("created_at_display", "title_str", "status_with_progress", "size_with_stats"):
            assert row.find_class(f"field-{field}")[0].text_content() == editable.find_class(f"field-{field}")[0].text_content()
        assert not row.xpath(".//input | .//button | .//*[@role='button'] | .//a[contains(@href, '/admin/')]")
        assert editable.find_class("action-select") and editable.find_class("snapshot-row-permission")


@override_settings(PUBLIC_INDEX=True)
def test_public_index_links_match_model_instances_and_skip_unrendered_manifests(client, list_collection):
    sealed, started = list_collection
    with CaptureQueriesContext(connection) as captured:
        response = client.get("/public/", HTTP_HOST=WEB_TEST_HOST)
    assert response.status_code == 200
    html = response.content.decode()
    sealed_row = _row(html, f"/{sealed.archive_path_from_db}")
    started_row = _row(html, f"/{started.archive_path_from_db}")

    fragments, card_id, sizes = _expected_links(sealed)
    assert _rendered_fragments(sealed_row) == fragments
    # File icons open the plugin card; resolving its preview belongs on detail.
    assert fragments["wget"] == "#wget"
    assert fragments["responses"] == "#responses"
    assert fragments["singlefile"] == "#singlefile"
    assert fragments["chrome"] == "#chrome"
    assert "screenshot" not in fragments
    # The screenshot has no usable file, so the card falls back to responses.
    assert ArchiveResult.objects.get(pk=card_id).plugin == "responses"
    assert f"_card/{card_id}" in sealed_row
    assert 'favicon/favicon.ico" data-fallbacks=""' in sealed_row
    succeeded = sealed.archiveresult_set.filter(status=ArchiveResult.StatusChoices.SUCCEEDED).count()
    assert f'title="{succeeded} successful outputs"' in sealed_row
    assert f">{succeeded} results</small>" in sealed_row
    # Sizes are each plugin's summed output_size, as stored.
    assert sizes["chrome"] == sum(sealed.archiveresult_set.filter(plugin="chrome").values_list("output_size", flat=True)) == 100

    _, started_card_id, _ = _expected_links(started)
    assert f"_card/{started_card_id}" in started_row
    _assert_hook_progress(fromstring(started_row))
    assert _rendered_fragments(started_row) == {"screenshot": "#screenshot", "dom": "#dom"}
    assert 'data-tooltip="Images"' in started_row and 'data-tooltip="Web"' in started_row

    _assert_only_linkable_manifests_shipped(captured.captured_queries)
    document = fromstring(html)
    for plugin in (*fragments, "screenshot", "dom"):
        template = document.get_element_by_id(f"abx-file-icon-{plugin}")
        assert template.get("data-fragment") == f"#{get_plugin_name(plugin)}"
        assert template.find_class(f"abx-output-icon--{plugin}")


def test_admin_changelist_links_match_model_instances_and_skip_unrendered_manifests(client, admin_user, list_collection):
    sealed, started = list_collection
    client.force_login(admin_user)
    url = reverse("admin:core_snapshot_changelist")
    # The first admin request provisions per-process rows (machine, API token).
    assert client.get(url, HTTP_HOST=ADMIN_TEST_HOST).status_code == 200
    with CaptureQueriesContext(connection) as captured:
        response = client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    row = _row(response.content.decode(), f'value="{sealed.pk}"')

    fragments, _card_id, _sizes = _expected_links(sealed)
    # The admin lists plugins whose first successful result saved bytes; here
    # that is every linked plugin, so both pages show the same links.
    piles = fromstring(row).find_class("files-icon-pile")
    assert _rendered_fragments(row) == fragments
    assert len(fromstring(row).find_class("files-icon-pile-top")) == len(piles)
    assert not fromstring(row).find_class("files-icon-pile-popup")
    assert "snapshot-thumbnail-initial" in row and "data-admin-preview" not in row
    started_row = _row(response.content.decode(), f'value="{started.pk}"')
    status = fromstring(started_row).find_class("field-status_with_progress")[0]
    _assert_hook_progress(status)
    assert not status.text_content().strip()
    assert "screenshot/screenshot.png?" in started_row and "<iframe" not in started_row
    assert re.search(r'class="snapshot-url-favicon" src="[^"]*favicon/favicon\.ico"', row)

    _assert_only_linkable_manifests_shipped(captured.captured_queries, images_only=True)
    html = response.content.decode()
    document = fromstring(html)
    used = {plugin for pile in document.find_class("files-icon-pile") for plugin in json.loads(pile.get("data-files-icons"))}
    defined = re.findall(r'<template id="abx-file-icon-([a-z0-9_]+)"', html)
    assert len(defined) == len(set(defined))
    assert set(defined) == used, "the list must not ship artwork for plugins absent from its rows"
    for plugin in used:
        template = document.get_element_by_id(f"abx-file-icon-{plugin}")
        assert template.get("data-fragment") == fragments.get(plugin, f"#{plugin}")


def test_admin_grid_keeps_running_and_sealed_cards_without_hidden_file_icons(client, admin_user, list_collection):
    sealed, started = list_collection
    # The compact grid shows both captures without the desktop table's file piles.
    Snapshot.objects.filter(pk=started.pk).update(bookmarked_at=sealed.bookmarked_at + timedelta(minutes=1))
    client.force_login(admin_user)
    with CaptureQueriesContext(connection) as queries:
        response = client.get(reverse("admin:grid"), HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    html = response.content.decode()
    cards = fromstring(html).find_class("cards")[0].xpath("./div")
    assert len(cards) == 2
    assert [card.find_class("title-text")[0].text_content() for card in cards] == ["Started list row", "Sealed list row"]
    assert [card.xpath('.//input[@name="_selected_action"]/@value')[0] for card in cards] == [str(started.pk), str(sealed.pk)]
    for card in cards:
        thumbnails = card.find_class("card-thumbnail")
        assert len(thumbnails) == 1 and thumbnails[0].tag == "a" and thumbnails[0].get("href")
        assert not card.find_class("files-icons")
    _assert_hook_progress(cards[0])
    assert "screenshot.png" in cards[0].xpath(".//template/img/@src")[0]
    assert "favicon.ico" in cards[1].find_class("link-favicon")[0].get("src")
    shipped = _manifests_shipped(queries)
    assert set(shipped) == {("screenshot", "succeeded"), ("favicon", "succeeded"), ("dom", "succeeded"), ("wget", "started")}
    assert not any("json_each" in query["sql"] or "jsonb_each" in query["sql"] for query in queries)
    if connection.vendor == "sqlite":
        sql = next(query["sql"] for query in queries if 'FROM "core_archiveresult"' in query["sql"])
        with connection.cursor() as cursor:
            plan = " ".join(row[-1] for row in cursor.execute("EXPLAIN QUERY PLAN " + sql))
        assert "USING COVERING INDEX" in plan and "USING INTEGER PRIMARY KEY" in plan, plan
        # Grouping after a rowid union copies unprojected manifests into the
        # sorter, even for active hooks which only contribute progress.
        assert "TEMP B-TREE FOR GROUP BY" not in plan, plan


def test_grid_sidebar_links_keep_the_grid_route(admin_client, list_collection):
    grid = reverse("admin:grid")
    response = admin_client.get(grid, {"sidebar": "tags"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    sidebar = fromstring(response.content).get_element_by_id("folder-sidebar")
    assert sidebar.find_class("library-root-link")[0].get("href") == grid + "?sidebar=tags"
    modes = sidebar.xpath(".//a[@data-sidebar-mode-link]/@href")
    assert modes and all(link.split("?")[0] == grid for link in modes)


def test_admin_icon_order_counts_all_hook_files_once(client, admin_user, list_collection):
    snapshot = list_collection[0]
    # chrome's two hooks save 100 bytes, larger than hashes' 80 bytes. Keeping
    # only its first successful hook incorrectly sorts chrome as 40 bytes.
    client.force_login(admin_user)
    response = client.get(reverse("admin:core_snapshot_changelist"), HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    row = _row(response.content.decode(), f'value="{snapshot.pk}"')
    plugins = list(_rendered_fragments(row))
    assert plugins.index("chrome") < plugins.index("hashes")


@pytest.mark.parametrize("title", [None, "Pending...", "https://sqlite.org/article", "Saved title"])
def test_admin_untitled_url_opens_snapshot_details(client, admin_user, list_collection, title):
    snapshot = list_collection[0]
    Snapshot.objects.filter(pk=snapshot.pk).update(title=title)
    client.force_login(admin_user)
    response = client.get(reverse("admin:core_snapshot_changelist"), HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    row = fromstring(_row(response.content.decode(), f'value="{snapshot.pk}"'))
    visible_url = row.find_class("snapshot-original-url")[0]
    detail_url = row.find_class("snapshot-title-detail-hitbox")[0].get("href")
    assert visible_url.get("href") == (snapshot.url if title == "Saved title" else detail_url)
    assert visible_url.get("data-original-url") == snapshot.url
    assert snapshot.url.removeprefix("https://") in visible_url.text_content()


def test_list_result_sizes_deduplicate_overlapping_failed_hooks_in_one_query(list_collection):
    from archivebox.core.list_results_util import load_snapshot_list_results

    snapshot = list_collection[0]
    plugin_dir = snapshot.output_dir / "dns"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    for name, content in {"shared.txt": b"12345", "first.txt": b"1234567", "second.txt": b"12345678901"}.items():
        (plugin_dir / name).write_bytes(content)
    _result(snapshot, "dns", hook="10", output_files={"shared.txt": {"size": 5}, "first.txt": {"size": 7}})
    _result(
        snapshot,
        "dns",
        ArchiveResult.StatusChoices.FAILED,
        hook="20",
        output_files={"shared.txt": {"size": 5}, "second.txt": {"size": 11}},
    )

    with CaptureQueriesContext(connection) as captured:
        summary = load_snapshot_list_results([snapshot])[snapshot.pk]
        sizes = summary.output_sizes
    assert len(captured) == 1
    assert sizes["dns"] == sum(path.stat().st_size for path in plugin_dir.iterdir()) == 23
    shipped = _manifests_shipped(captured.captured_queries)
    assert shipped[("dns", ArchiveResult.StatusChoices.FAILED)] is not None
    assert shipped[("title", ArchiveResult.StatusChoices.FAILED)] is None
    single = next(row for row in summary.results if row.plugin == "favicon")
    assert single.embed_path() is not None
    assert single._output_files is None
    assert single.embed_path() is not None
    siblings = [row for row in summary.results if row.plugin == "dns"]
    assert len(siblings) == 2
    assert all(row._output_files is not None for row in siblings)


def test_list_large_result_text_keeps_icon_path_checks(list_collection):
    from archivebox.core.list_results_util import load_snapshot_list_results

    snapshot = list_collection[0]
    snapshot.archiveresult_set.filter(plugin="git").delete()
    result = _result(snapshot, "git", output_str="repository " * 2000, output_files={"repo/source.py": {"size": 60}})

    def icon():
        summary = load_snapshot_list_results([snapshot], images_only=True)[snapshot.pk]
        return next(row for row in summary.results if row.id == str(result.pk))

    row = icon()
    assert row.icon_anchor() == "git" and row.output_size == 60
    if connection.vendor == "sqlite" and connection.get_database_version() >= (3, 43):
        assert row.output_str == ""
    ArchiveResult.objects.filter(pk=result.pk).update(output_str="\u2003" * 100 + "/old/archive/git")
    assert icon().icon_anchor() is None
    ArchiveResult.objects.filter(pk=result.pk).update(output_str="git/" + "dir/" * 50 + "index.html", output_files={})
    assert icon().icon_anchor() == "git"


def test_active_grid_only_reads_image_payloads(list_collection):
    from archivebox.core.list_results_util import load_snapshot_list_results

    snapshot = list_collection[1]
    files = {f"src/{index}.py": {"size": 100} for index in range(BIG_MANIFEST_ENTRIES)}
    _result(snapshot, "git", output_str="git/repo", output_files=files)
    _result(snapshot, "responses", "failed", output_str="timed out", output_files=files)
    with CaptureQueriesContext(connection) as queries:
        summary = load_snapshot_list_results([snapshot], images_only=True, grid=True)[snapshot.pk]
    assert len(queries) == 1
    assert summary.status_counts == {"started": 1, "succeeded": 3, "failed": 1}
    assert summary.thumbnail_image_paths == (("screenshot", "screenshot/screenshot.png"),)
    assert {row.plugin for row in summary.results} == {"git", "responses", "screenshot", "dom", "wget"}
    for row in summary.results:
        if row.plugin != "screenshot":
            assert (row.output_size, row.output_str, row.output_files_json) == (0, "", None)


def test_admin_progress_avoids_reading_past_large_failed_manifests(list_collection):
    from archivebox.core.list_results_util import load_snapshot_list_results

    snapshot = list_collection[0]
    failed = snapshot.archiveresult_set.get(plugin="title")
    _result(snapshot, "dns", hook="01", output_files={"shared": {"size": 3}})
    _result(snapshot, "dns", "failed", hook="02", output_files={"shared": {"size": 3}, "partial": {"size": 7}})
    with CaptureQueriesContext(connection) as queries:
        summary = load_snapshot_list_results([snapshot], images_only=True)[snapshot.pk]
    assert len(queries) == 1
    assert summary.status_counts["failed"] == 2
    assert summary.output_sizes["dns"] == 10
    row = next(r for r in summary.results if r.id == str(failed.pk))
    assert (row.plugin, row.status, row.output_files_json) == ("title", "failed", None)
    if connection.vendor == "sqlite" and connection.get_database_version() >= (3, 43):
        assert (row.output_str, row.output_size) == ("", 0)
        with connection.cursor() as cursor:
            plan = " ".join(r[-1] for r in cursor.execute("EXPLAIN QUERY PLAN " + queries[0]["sql"]))
        assert "SEARCH sibling USING COVERING INDEX" in plan, plan


def test_list_results_order_references_without_sorting_manifest_payloads(list_collection):
    from archivebox.core.list_results_util import load_snapshot_list_results

    snapshot = list_collection[0]
    first = _result(snapshot, "dns", hook="99", output_str="dns/first.json", output_files={"first.json": {"size": 5}})
    _result(snapshot, "dns", hook="00", output_str="dns/second.json", output_files={"second.json": {"size": 7}})
    with CaptureQueriesContext(connection) as captured:
        summaries = load_snapshot_list_results(list_collection)
    assert len(captured) == 1
    for snapshot in list_collection:
        expected = list(snapshot.archiveresult_set.exclude(plugin="").order_by("plugin", "id").values_list("pk", flat=True))
        assert [row.id for row in summaries[snapshot.pk].results] == [str(pk) for pk in expected]
    selected = summaries[first.snapshot_id].first_succeeded_by_plugin()["dns"]
    assert selected.id == str(first.pk)
    assert selected.embed_path() == "dns/first.json"
    assert "ORDER BY" not in captured[0]["sql"]
    if connection.vendor == "sqlite":
        with connection.cursor() as cursor:
            cursor.execute("EXPLAIN QUERY PLAN " + captured[0]["sql"])
            plan = " ".join(str(row[-1]) for row in cursor.fetchall())
        assert "USE TEMP B-TREE" not in plan, plan


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        ({"output.html": 500, "nested/INDEX.HTML": 1, "other/index.html": 1000}, "nested/INDEX.HTML"),
        ({"first/foo.html": 7, "second/bar.PDF": 8, "large.png": 1000}, "second/bar.PDF"),
        ({"first/foo.html": 7, "second/bar.html": 7}, "first/foo.html"),
        ({"image.png": 1000, "nested/.html": 9999, "article.json": 1}, "article.json"),
        ({"nested/.html": 9999, "image.png": 1}, "image.png"),
        ({"stdout.log": 1000, "hook.pid": 1000, "run.sh": 1000, "result.txt": 1}, "result.txt"),
        ({"unknown": 1000, "nested/.html": 9999}, None),
        ({"negative.html": -1, "valid.html": 1}, "valid.html"),
    ],
)
def test_list_fallback_preserves_name_extension_size_and_tie_priorities(snapshot, files, expected):
    from archivebox.core.list_results_util import load_snapshot_list_results

    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="responses",
        status=ArchiveResult.StatusChoices.SUCCEEDED,
        output_files={path: {"size": size} for path, size in files.items()},
    )
    expected_path = f"responses/{expected}" if expected is not None else None
    assert result.embed_path() == expected_path
    summary = load_snapshot_list_results([snapshot])[snapshot.pk]
    assert next(row for row in summary.results if row.id == str(result.pk)).embed_path() == expected_path


def test_list_fallback_ignores_malformed_sizes(snapshot):
    from archivebox.core.list_results_util import load_snapshot_list_results

    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="responses",
        status=ArchiveResult.StatusChoices.SUCCEEDED,
        output_files={"malformed.html": {"size": "invalid"}, "valid.html": {"size": 1}},
    )
    summary = load_snapshot_list_results([snapshot])[snapshot.pk]
    assert next(row for row in summary.results if row.id == str(result.pk)).embed_path() == "responses/valid.html"


@override_settings(PUBLIC_INDEX=True)
def test_warm_public_list_reflects_result_save_without_modified_at(client, list_collection):
    snapshot = list_collection[0]
    result = snapshot.archiveresult_set.get(plugin="favicon")
    assert client.get("/public/", HTTP_HOST=WEB_TEST_HOST).status_code == 200
    previous_modified_at = result.modified_at
    result.output_str = "favicon/replacement.ico"
    result.output_files = {"replacement.ico": {"size": 300}}
    result.save(update_fields=["output_str", "output_files"])
    result.refresh_from_db()
    assert result.modified_at == previous_modified_at

    response = client.get("/public/", HTTP_HOST=WEB_TEST_HOST)
    assert response.status_code == 200
    row = _row(response.content.decode(), f"/{snapshot.archive_path_from_db}")
    assert 'favicon/replacement.ico" data-fallbacks=""' in row
    assert 'favicon/favicon.ico"' not in row


@pytest.mark.parametrize("public", [True, False])
@override_settings(PUBLIC_INDEX=True)
def test_favicon_fallbacks_request_each_saved_path_once(client, admin_user, list_collection, public):
    from urllib.parse import urlsplit

    from archivebox.core.routes_util import get_snapshot_host

    public_snapshot = list_collection[0]
    private_snapshot = Snapshot.objects.create(
        url="https://sqlite.org/private",
        title="Private archived favicon",
        crawl=public_snapshot.crawl,
        status=Snapshot.StatusChoices.SEALED,
        config={"PERMISSIONS": "private"},
    )
    snapshot = public_snapshot if public else private_snapshot
    if not public:
        client.force_login(admin_user)
    _result(private_snapshot, "favicon", output_str="favicon/favicon.ico", output_files={"favicon.ico": {"size": 300}})
    if public:
        private_icon = client.get("/favicon/favicon.ico", HTTP_HOST=get_snapshot_host(str(private_snapshot.pk)))
        assert private_icon.status_code == 302
        assert urlsplit(private_icon["Location"]).path == "/admin/core/snapshot/replay-auth/"

    for hook, name in (("option-1", "alternate.ico"), ("option-2", "alternate-two.ico")):
        _result(snapshot, "favicon", hook=hook, output_str=f"favicon/{name}", output_files={name: {"size": 300}})

    def render():
        route = "/public/" if public else reverse("admin:core_snapshot_change", args=[snapshot.pk])
        with CaptureQueriesContext(connection) as queries:
            response = client.get(route, HTTP_HOST=WEB_TEST_HOST if public else ADMIN_TEST_HOST)
        assert response.status_code == 200
        document = fromstring(response.content)
        if public:
            assert not document.xpath(f'//tr[@data-snapshot-id="{private_snapshot.pk}"]')
            (icon,) = document.xpath(f'//tr[@data-snapshot-id="{snapshot.pk}"]//template//img[@class="link-favicon"]')
        else:
            (icon,) = document.xpath('//img[@alt="Favicon"]')
        assert urlsplit(icon.get("src")).hostname == get_snapshot_host(str(snapshot.pk)).split(":", 1)[0]
        hrefs = [icon.get("src"), *icon.get("data-fallbacks", "").split(",")]
        result_queries = sum('FROM "core_archiveresult"' in query["sql"] for query in queries.captured_queries)
        return [urlsplit(href).path for href in hrefs], result_queries

    expected = ["/favicon/favicon.ico", "/favicon/alternate.ico", "/favicon/alternate-two.ico"]
    assert render()[0] == expected
    _, baseline_count = render()
    assert baseline_count > 0
    for hook, name in (("same-as-first", "favicon.ico"), ("same-as-second", "alternate.ico")):
        _result(snapshot, "favicon", hook=hook, output_str=f"favicon/{name}", output_files={name: {"size": 300}})
    assert render() == (expected, baseline_count)


def test_admin_detail_preserves_explicit_result_output_path(client, admin_user, list_collection):
    snapshot, _started = list_collection
    result = snapshot.archiveresult_set.get(plugin="favicon")
    result.output_str = "favicon/selected.ico"
    result.output_files = {"favicon.ico": {"size": 300}, "selected.ico": {"size": 100}}
    result.save(update_fields=["output_str", "output_files"])
    assert result.embed_path() == "favicon/selected.ico"

    client.force_login(admin_user)
    response = client.get(reverse("admin:core_snapshot_change", args=[snapshot.pk]), HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    page = response.content.decode()
    favicon = re.search(r'<img src="([^"]+)" alt="Favicon"', page)
    assert favicon is not None
    assert favicon.group(1).endswith("/favicon/selected.ico")


@override_settings(PUBLIC_INDEX=True)
def test_public_progress_shares_the_list_bar_and_only_sends_changed_outputs(client, list_collection):
    private, started = list_collection
    private.config = {"PERMISSIONS": "private"}
    private.save(update_fields=["config"])
    private.refresh_from_db()
    assert private.permissions == "private"
    response = client.get(f"/progress.json?rows={private.pk},{started.pk}", HTTP_HOST=WEB_TEST_HOST)
    assert response.status_code == 200
    assert set(response.json()) == {str(started.pk)}
    status, bar, title, url, files, version, kind = response.json()[str(started.pk)]
    assert (status, title, kind) == ("started", started.title, "primary_preview")
    _assert_hook_progress(fromstring(f"<div>{bar}</div>"))
    assert "screenshot/screenshot.png" in url and 'data-tooltip="Images"' in files
    refresh = client.get(f"/progress.json?rows={started.pk}:{version}", HTTP_HOST=WEB_TEST_HOST)
    assert refresh.json()[str(started.pk)] == [status, bar, title, "", None, version, kind]
    # A second capture can replace the bytes at the same path. Only its
    # publication should refresh the image, not unrelated successful outputs.
    _result(started, "title", output_str="SQLite")
    changed = client.get(f"/progress.json?rows={started.pk}:{version}", HTTP_HOST=WEB_TEST_HOST).json()[str(started.pk)]
    assert changed[3] == "" and changed[4] is not None
    _result(started, "screenshot", hook="55", output_str="screenshot/screenshot.png", output_files={"screenshot.png": {"size": 4096}})
    updated = client.get(f"/progress.json?rows={started.pk}:{changed[5]}", HTTP_HOST=WEB_TEST_HOST).json()[str(started.pk)]
    assert "screenshot/screenshot.png" in updated[3] and updated[3] != url
    assert client.get(f"/progress.json?rows={started.pk}:{updated[5]}", HTTP_HOST=WEB_TEST_HOST).json()[str(started.pk)][3:5] == ["", None]
    assert client.get(f"/progress.json?poll=1&rows={started.pk}", HTTP_HOST=WEB_TEST_HOST).status_code == 403
