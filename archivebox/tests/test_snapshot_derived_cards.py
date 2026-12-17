"""Derived snapshot cards can share files or link to related snapshots."""

import pytest
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied
from django.test import Client
from lxml.html import fromstring

from archivebox.core.models import Snapshot
from archivebox.crawls.models import Crawl
from archivebox.plugins.host import ArchiveBoxHost, host
from archivebox.tests.conftest import WEB_TEST_HOST


pytestmark = pytest.mark.django_db


def _snapshot(crawl, host_name, *, parent=None, permissions="public"):
    return Snapshot.objects.create(
        crawl=crawl,
        parent_snapshot=parent,
        url=f"https://{host_name}/",
        config={"PERMISSIONS": permissions},
    )


def test_plugin_owned_derived_card_is_not_a_saved_output(admin_user):
    crawl = Crawl.objects.create(created_by=admin_user, urls="https://source.example/")
    snapshot = _snapshot(crawl, "source.example")

    _snapshot(crawl, "child.example", parent=snapshot)
    response = Client().get(snapshot.get_absolute_url(), HTTP_HOST=WEB_TEST_HOST)
    assert response.status_code == 200
    card = fromstring(response.content).xpath('//div[@data-plugin-name="networkgraph"]')
    assert len(card) == 1
    assert card[0].get("data-output-group") == "metadata"
    assert not card[0].get("data-output-path")
    assert not card[0].get("data-preview-url")
    assert not card[0].xpath(".//iframe | .//*[@download] | .//button")
    assert "".join(card[0].xpath(".//div[@class='thumb-body']//h4/text()")).strip() == "Graph"
    assert card[0].xpath(".//a/@target") == ["_blank", "_blank"]
    assert all(path.endswith(f"/admin/graph/?snapshot={snapshot.pk}") for path in card[0].xpath(".//a/@href"))
    assert "child.example" in card[0].text_content()
    assert not snapshot.archiveresult_set.exists()
    assert snapshot.get_html_details_context()["snapshot_cards"] == []


def test_snapshot_relationships_are_bounded_and_do_not_trust_presentation_cookie(rf, admin_user, django_assert_num_queries):
    crawl = Crawl.objects.create(created_by=admin_user, urls="https://source.example/")
    parent = _snapshot(crawl, "private-parent.example", permissions="private")
    snapshot = _snapshot(crawl, "source.example", parent=parent)
    _snapshot(crawl, "private-child.example", parent=snapshot, permissions="private")
    child = _snapshot(crawl, "visible-child.example", parent=snapshot)
    _snapshot(crawl, "unlisted-child.example", parent=snapshot, permissions="unlisted")

    request = rf.get("/", HTTP_COOKIE="archivebox_admin_logged_in=1")
    request.user = AnonymousUser()
    with django_assert_num_queries(3) as captured:
        visible = host.snapshot_relationships(request, snapshot_id=snapshot.pk, limit=1)
    assert visible["parent"] is None
    assert [row["id"] for row in visible["children"]] == [str(child.pk)]
    assert "LIMIT 1" in captured.captured_queries[-1]["sql"]

    detail_host = ArchiveBoxHost(detail_request=request, detail_snapshot=snapshot)
    with django_assert_num_queries(2):
        assert detail_host.snapshot_relationships(request, snapshot_id=snapshot.pk, limit=1) == visible
    with django_assert_num_queries(1):
        assert detail_host.snapshot_relationships(request, snapshot_id=parent.pk)["root"] is None
    with pytest.raises(PermissionDenied):
        host.snapshot_neighborhood_records(request, ids=[str(snapshot.pk)])
    request.user = admin_user
    assert host.snapshot_relationships(request, snapshot_id=snapshot.pk)["parent"] is None
    assert host.snapshot_relationships(request, snapshot_id=parent.pk)["root"]["id"] == str(parent.pk)


def test_neighborhood_resolves_exact_capture_urls_and_discovered_parents(rf, admin_user, monkeypatch):
    crawl = Crawl.objects.create(created_by=admin_user, urls="https://source.example/")
    parent = _snapshot(crawl, "first-parent.example", permissions="private")
    other = _snapshot(crawl, "other-parent.example")
    selected = _snapshot(crawl, "source.example", parent=parent)
    later_crawl = Crawl.objects.create(created_by=admin_user, urls="https://source.example/")
    latest = _snapshot(later_crawl, "source.example", parent=other)
    child = _snapshot(crawl, "child.example", parent=selected)

    request = rf.get("/")
    request.user = admin_user
    from unittest.mock import Mock

    saved_outputs = Mock(side_effect=lambda directories: (directories[0], []))
    monkeypatch.setattr(host, "_saved_url_outputs", saved_outputs)
    selected_record, latest_record = host.snapshot_neighborhood_records(request, ids=[str(selected.pk)], urls=[selected.url])
    assert [selected_record["id"], latest_record["id"]] == [str(selected.pk), str(latest.pk)]
    assert selected_record["parent_id"] == str(parent.pk)
    assert selected_record["parents"] == [{"id": str(parent.pk), "url": parent.url}, {"id": str(other.pk), "url": other.url}]
    assert selected_record["children"] == [{"id": str(child.pk), "url": child.url}]
    saved_outputs.assert_not_called()
    assert selected_record["saved_url_outputs"]()[1] == []
    saved_outputs.assert_called_once()


@pytest.mark.django_db(transaction=True)
def test_gallery_consolidates_identical_images_without_losing_file_links(snapshot, cached_abxpkg_lib_dir):
    from archivebox.plugins.cards import full_card
    from archivebox.tests.test_archive_result_service import _run_shipped_snapshot_hook
    from archivebox.tests.test_snapshot_output_cards import save_response_image

    first, second = "responses/all/first.png", "responses/all/second.png"
    result = save_response_image(snapshot, "all/first.png")
    (snapshot.output_dir / second).write_bytes((snapshot.output_dir / first).read_bytes())
    result.output_files["all/second.png"] = result.output_files["all/first.png"]
    result.save()
    # Equal sizes alone cannot establish that two responses are identical.
    assert len(full_card(snapshot, first, {}, "gallery")["files"]) == 2
    _, result = _run_shipped_snapshot_hook(
        snapshot,
        plugin="hashes",
        hook_name="on_Snapshot__93_hashes.py",
        lib_dir=cached_abxpkg_lib_dir,
    )
    assert result.status == "succeeded"
    snapshot.status = Snapshot.StatusChoices.SEALED
    snapshot.save(update_fields=["status"])
    gallery = next(card for card in snapshot.get_html_details_context()["snapshot_cards"] if card["name"] == "gallery")
    assert len(fromstring(gallery["fragment"]).xpath(".//img")) == 1
    assert [item["path"] for item in full_card(snapshot, first, {}, "gallery")["files"]] == [first]
    assert full_card(snapshot, second, {}, "gallery")["file"]["path"] == second


@pytest.mark.django_db(transaction=True)
def test_urls_card_merges_two_parser_outputs(snapshot, live_server, browser_runtime, cached_abxpkg_lib_dir):
    import json
    from pathlib import Path
    from urllib.parse import urlsplit

    from playwright.sync_api import expect, sync_playwright

    from archivebox.machine.models import Machine
    from archivebox.tests.test_archive_result_service import _run_shipped_snapshot_hook

    port = urlsplit(live_server.url).port
    machine = Machine.current()
    machine.config = {**machine.config, "BASE_URL": f"http://archivebox.localhost:{port}"}
    machine.save(update_fields=["config"])
    snapshot.url = "https://crontab.guru/"
    snapshot.permissions = "public"
    snapshot.save(update_fields=["url", "permissions"])
    html = (Path(__file__).parent / "fixtures/crontab-resources/page.html").read_bytes()
    folder = snapshot.output_dir / "readability"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "content.html").write_bytes(html)
    links = fromstring(html).xpath('//a[starts-with(@href, "https://")]/@href')
    (folder / "content.txt").write_text("\n".join(links))
    observed = []
    for plugin, order in (("parse_html_urls", 70), ("parse_txt_urls", 71)):
        _, result = _run_shipped_snapshot_hook(
            snapshot,
            plugin=plugin,
            hook_name=f"on_Snapshot__{order}_{plugin}.py",
            lib_dir=cached_abxpkg_lib_dir,
        )
        assert result.status == "succeeded"
        lines = (snapshot.output_dir / plugin / "urls.jsonl").read_text().splitlines()
        observed.append({json.loads(line)["url"] for line in lines})

    shared = "https://github.com/cronitorio/cronitor-cli"
    assert shared in observed[0] & observed[1]
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=[*browser_runtime["chrome_args"], "--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
        )
        page = browser.new_page()
        page.goto(f"http://web.archivebox.localhost:{port}{snapshot.get_absolute_url()}#parse_txt_urls")
        expect(page.locator('.thumb-card[data-plugin-name="urls"].selected-card')).to_have_count(1)
        frame = page.frame_locator("#main-frame")
        rows = frame.locator("article.row")
        expect(rows).to_have_count(len(observed[0] | observed[1]))
        row = rows.filter(has_text=shared)
        expect(row).to_have_count(1)
        expect(row).to_contain_text("parse_txt_urls/urls.jsonl")
        expect(row).to_contain_text("parse_html_urls/urls.jsonl")
        browser.close()
