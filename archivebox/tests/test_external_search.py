"""Exercise an installed search provider against another running ArchiveBox."""

import json
from urllib.parse import urlsplit

import pytest

from archivebox.tests import user_manager
from archivebox.tests.conftest import cli_env, set_machine_config, start_archivebox_server, stop_archivebox_process
from archivebox.tests.test_orm_helpers import use_archivebox_db


@pytest.mark.django_db(transaction=True)
def test_external_search(live_server, api_token, crawl, initialized_archive, free_tcp_port_factory, request, browser_runtime):
    from playwright.sync_api import expect, sync_playwright
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    permissions = {"pathlib": "private", "asyncio": "unlisted", "logging": "public", "sqlite3": "public", "csv": "public"}
    for name, visibility in permissions.items():
        Snapshot.objects.create(
            crawl=crawl,
            url=f"https://docs.python.org/3/library/{name}.html",
            title=f"Python documentation · {name}",
            status="sealed",
            retry_at=None,
            config={"PERMISSIONS": visibility},
        )

    # Use the real search API on the other collection. Only the temporary
    # provider handles authentication and translation of its REST response.
    plugin = initialized_archive / "custom_plugins" / "search_backend_archivebox"
    plugin.mkdir(parents=True)
    (plugin / "config.json").write_text(
        json.dumps(
            {
                "name": "search_backend_archivebox",
                "search_operators": {"server": {"icon": "globe", "description": "Search a connected server"}},
                "properties": {"SEARCH_BACKEND_ARCHIVEBOX_ENABLED": {"type": "boolean", "default": True}},
            },
        ),
    )
    (plugin / "app.py").write_text("""
import os
import requests

def search_suggestions(operator, prefix):
    return ["archivebox.localhost"]

def stream_external_snapshots(query, *, sources, stop_event, **options):
    if sources == {"archivebox.localhost"}:
        yield from search_external_snapshots(query, **options)

def search_external_snapshots(query, *, search_mode, user, config):
    if not user.is_superuser:
        return
    port = os.environ["REMOTE_ARCHIVE_PORT"]
    # REST omits the permissions field. Ask the remote search engine for
    # each visibility separately so the provider reports the actual value.
    for visibility in ("private", "unlisted", "public"):
        response = requests.get(
            f"http://127.0.0.1:{port}/api/v1/core/snapshots",
            headers={"Host": f"api.archivebox.localhost:{port}", "X-ArchiveBox-API-Key": os.environ["REMOTE_ARCHIVE_KEY"]},
            params={"search": f"({query}) AND permissions:{visibility}", "search_mode": search_mode},
            timeout=5,
        )
        response.raise_for_status()
        for item in response.json()["items"]:
            yield dict(external_server=f"archivebox.localhost:{port}", url=item["url"], title=item["title"],
                       snapshot_url=item["replay_url"], created_at=item["created_at"], permissions=visibility,
                       metadata={"source_type": "ArchiveBox", "tags": item["tags"], "stats": str(item["num_archiveresults"]) + " results"})
""")
    local_port = free_tcp_port_factory()
    env = cli_env(
        live=True,
        BASE_URL=f"http://archivebox.localhost:{local_port}",
        WEB_CONCURRENCY="1",
        SNAPSHOTS_PER_PAGE="4",
        REMOTE_ARCHIVE_PORT=str(port),
        REMOTE_ARCHIVE_KEY=api_token.token,
    )
    server = start_archivebox_server(initialized_archive, port=local_port, env=env, log_name="search.log")
    request.addfinalizer(lambda: stop_archivebox_process(server))
    with use_archivebox_db(initialized_archive):
        owner = user_manager().create_superuser(username="admin", password="testpassword")
        url = "https://docs.python.org/3/library/"
        local = Crawl.objects.create(urls=url, created_by=owner, status="sealed", retry_at=None)
        snapshot = Snapshot.objects.create(crawl=local, url=url, title="The Python Standard Library", status="sealed", retry_at=None)
    origin = f"http://admin.archivebox.localhost:{local_port}"
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 1440, "height": 720})
        page.set_default_timeout(10000)
        page.goto(f"{origin}/admin/login/?next=/admin/core/snapshot/")
        page.locator("#id_username").fill(owner.username)
        page.locator("#id_password").fill("testpassword")
        page.get_by_role("button", name="Log in", exact=True).click()
        field = page.locator('#changelist-search [role="combobox"]')
        field.fill("meta:python.org")
        with page.expect_event("requestfinished", predicate=lambda req: "/search-stream/" in req.url) as stream:
            field.press("Enter")
        response = stream.value.response()
        assert response and response.ok
        fragments = [json.loads(line.split(" ", 1)[1]) for line in response.text().splitlines() if line.startswith(("first ", "rows "))]
        assert str(snapshot.pk) in fragments[0]["html"] and "data-external-server" not in fragments[0]["html"]
        assert fragments[-1]["done"] and "data-external-server" in fragments[-1]["html"]
        # The local result uses the same domain. Check only the remote previews.
        previews = fragments[-1]["html"].split("<tr data-external-server=")[1:]
        assert len(previews) == 3
        for row_html in previews:
            assert "/favicons/docs.python.org" in row_html.partition("field-title_str")[0]
        rows = page.locator("#result_list tbody tr")
        expect(rows).to_have_count(4)
        expect(rows.first).to_have_attribute("data-snapshot-id", str(snapshot.pk))
        expect(page.locator("input.action-select")).to_have_count(1)
        expect(page.locator("[data-pagination-count]")).to_have_text("1")
        remote = page.locator("tr[data-external-server]")
        expect(remote).to_have_count(3)
        assert (
            page.evaluate("""() => [...CSS.highlights.get('snapshot-search')].filter(
            range => range.toString() === 'python.org' && range.startContainer.parentElement.closest('.snapshot-original-url')
        ).length""")
            == 4
        )
        expect(remote.locator(".action-checkbox a svg")).to_have_count(3)
        expect(remote.first.locator(".action-checkbox a")).to_have_attribute("title", f"archivebox.localhost:{port}")
        expect(remote.locator(".field-title_str").filter(has_text="↗")).to_have_count(0)
        expect(remote.locator("button, [data-permissions-url], [aria-haspopup]")).to_have_count(0)
        for row in remote.all():
            name = row.locator(".field-title_str b").inner_text().split(" · ")[1]
            badge = row.locator(f'.field-permissions_badge [title="{permissions[name].title()}"]')
            expect(badge.locator("svg")).to_have_count(1)
            badge.click()
            expect(page.locator(".snapshot-permissions-menu")).to_have_count(0)
        rows.first.locator(".snapshot-permissions-button").click()
        expect(page.get_by_role("dialog", name="Share")).to_be_visible()
        page.keyboard.press("Escape")
        expect(page.get_by_role("dialog", name="Share")).to_be_hidden()
        page.set_viewport_size({"width": 390, "height": 844})
        remote.first.locator(".snapshot-row-permission").click()
        expect(page.locator(".snapshot-permissions-menu")).to_have_count(0)
        titles = rows.locator(".field-title_str > a:visible")
        expect(titles).to_have_count(4)
        assert len(set(titles.evaluate_all("links => links.map(a => a.getBoundingClientRect().x)"))) == 1
        page.set_viewport_size({"width": 1440, "height": 720})
        page.locator(".action-total-select").click()
        expect(page.locator("input.action-select:checked")).to_have_count(1)
        expect(remote.locator("input")).to_have_count(0)
        first_page = set(remote.all_text_contents())
        page.locator('.queryset-pagination [rel="next"]').click()
        expect(remote).to_have_count(2)
        expect(page.locator("input.action-select")).to_have_count(0)
        expect(page.locator('.queryset-pagination [aria-current="page"]')).to_have_text("2")
        assert first_page.isdisjoint(remote.all_text_contents())
        target = remote.first.locator(".action-checkbox a")
        href = target.get_attribute("href")
        assert href and urlsplit(href).port == port
        with page.expect_navigation() as navigation:
            target.click()
        assert navigation.value and navigation.value.ok
        page.goto(f"{origin}/admin/core/snapshot/grid/?q=meta:python.org")
        cards = page.locator(".cards [data-external-server]")
        expect(cards).to_have_count(3)
        expect(cards.locator(".card-info > a[title] svg")).to_have_count(3)
        expect(cards.locator('.card-media [title="Unlisted"]')).to_be_visible()
        cards.locator('.card-media [title="Unlisted"]').click()
        expect(page.locator(".snapshot-permissions-menu")).to_have_count(0)
        expect(page.locator("input.action-select")).to_have_count(1)
        field = page.locator('#changelist-search [role="combobox"]')
        field.fill("meta:asyncio")
        field.press("Enter")
        expect(page.locator(".cards [data-external-server]")).to_have_count(1)
        assert page.evaluate("() => [...CSS.highlights.get('snapshot-search')].map(range => range.toString())") == ["asyncio", "asyncio"]
        expect(page.locator("input.action-select")).to_have_count(0)
        expect(page.locator("[data-pagination-count]")).to_have_text("0")
        # Exercise typing and selecting the operator. A pasted complete
        # query alone cannot catch a missing declaration in the editor.
        page.goto(f"{origin}/admin/core/snapshot/")
        field.fill("serv")
        page.get_by_role("option", name="server: Search a connected server").click()
        page.get_by_role("option", name="archivebox.localhost", exact=True).click()
        field.press_sequentially("meta:python.org")
        field.press("Enter")
        expect(remote).to_have_count(5)
        expect(page.locator("thead .column-tags_inline + .external-source + .column-size_with_stats")).to_have_count(1)
        expect(page.locator("thead .column-status_with_progress, thead .column-files")).to_have_count(0)
        expect(remote.locator(".field-tags_inline + .external-source + .field-size_with_stats")).to_have_count(5)
        expect(page.locator("input.action-select")).to_have_count(0)
        # A broken tag layout can abort the stream after its first row.
        expect(remote.locator(".external-tags .tag-pill")).to_have_text(["alpha", "beta"] * 5)
        expect(remote.locator(".external-type:visible + .external-name:visible")).to_have_text([f"archivebox.localhost:{port}"] * 5)
        expect(remote.locator(".external-stats:visible")).to_have_text(["0 results"] * 5)
        # The normal compact list anchors the date under the thumbnail, even
        # on portrait tablets where a long peer name could displace it.
        for width, height in [(1024, 1366), (390, 844)]:
            page.set_viewport_size({"width": width, "height": height})
            preview = remote.first.locator(".field-preview_icon").bounding_box()
            date = remote.first.locator(".field-created_at_display").bounding_box()
            assert preview is not None and date is not None
            assert abs(date["x"] + date["width"] - preview["x"] - preview["width"]) < 2
            assert date["y"] >= preview["y"] + preview["height"]
            tags = remote.first.locator(".external-tags").bounding_box()
            stats = remote.first.locator(".external-stats:visible").bounding_box()
            assert tags is not None and stats is not None
            assert tags["x"] + tags["width"] < stats["x"]
            assert tags["y"] <= stats["y"] < tags["y"] + tags["height"]
            expect(remote.locator(".external-type:visible")).to_have_count(0)
            expect(remote.locator(".external-source a[aria-label]:visible")).to_have_count(5)
            title = remote.first.locator(".field-title_str > a").bounding_box()
            assert title is not None and title["width"] > width - 110
            expect(remote.locator(".external-stats:visible")).to_have_text(["0 results"] * 5)
        page.set_viewport_size({"width": 1440, "height": 720})
        expect(field.locator(".filter-badge").first).to_have_text("server:archivebox.localhost")
        field.fill('server:archivebox.localhost "Python documentation"')
        with page.expect_event("requestfinished", predicate=lambda req: "/search-stream/" in req.url):
            field.press("Enter")
        expect(page.locator("#changelist-search")).not_to_have_attribute("aria-busy", "true")
        assert (
            page.evaluate("() => [...CSS.highlights.get('snapshot-search')].map(range => range.toString())") == ["Python documentation"] * 5
        )
        browser.close()
    with use_archivebox_db(initialized_archive):
        assert list(Snapshot.objects.values_list("pk", flat=True)) == [snapshot.pk]


def test_external_operator():
    from django_abx_search.language import external_query

    providers = {"archive": "peer"}
    assert external_query('peer:"archive.org" "NASA science"', providers) == ("archive", {"archive.org"}, '"NASA science"')
    for text in ("nasa.gov peer:arquivo.pt peer:ARCHIVE.ORG", "(peer:arquivo.pt OR peer:archive.org) AND nasa.gov"):
        assert external_query(text, providers) == ("archive", {"archive.org", "arquivo.pt"}, "nasa.gov")
    for text in ('"peer:archive.org"', "https://archive.org/peer:archive.org", "nasa.gov"):
        assert external_query(text, providers) == (None, set(), text)
    for text in ("~peer:archive.org", "peer:archive.org OR nasa.gov", "peer:", 'peer:"archive.org'):
        with pytest.raises(ValueError):
            external_query(text, providers)
