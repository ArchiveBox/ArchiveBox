"""Graph touch gestures through the real admin page and browser input pipeline."""

from archivebox.tests.conftest import set_machine_config
from archivebox.tests import require
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright


@pytest.mark.django_db(transaction=True)
def test_graph_pinch_continues_with_one_finger(admin_user, snapshot, live_server, browser_runtime, tmp_path):
    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        try:
            page = browser.new_page(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(f"http://admin.archivebox.localhost:{port}/admin/login/?next=/admin/graph/")
            page.locator("#id_username").fill(admin_user.username)
            page.locator("#id_password").fill("testpassword")
            page.locator('input[type="submit"]').click()
            page.wait_for_url("**/admin/graph/")
            frame = page.frame_locator('iframe[title="Graph"]')
            expect(frame.locator("#detail .site").first).to_be_visible()
            canvas = frame.locator("#plot canvas")
            expect(canvas).to_be_visible()
            box = canvas.bounding_box()
            assert box is not None
            x, y = box["x"] + box["width"] * 0.25, box["y"] + box["height"] * 0.85
            cdp = page.context.new_cdp_session(page)
            for step in range(3):
                if step == 1:
                    frame.locator("#detail .site").first.tap()
                    expect(frame.locator("#detail .pageNode").first).to_be_visible()
                    expect(frame.locator("#scope")).to_contain_text(require(urlsplit(snapshot.url).hostname))
                elif step == 2:
                    frame.get_by_role("button", name="Back", exact=True).tap()
                    expect(frame.locator("#detail .site").first).to_be_visible()
                expect(canvas).to_be_visible()
                # CDP sends trusted touch input. Lifting only one finger must
                # transition out of the two-pointer dolly state before moving.
                for kind, points in (
                    ("touchStart", [{"id": 1, "x": x - 30, "y": y}, {"id": 2, "x": x + 30, "y": y}]),
                    ("touchMove", [{"id": 1, "x": x - 45, "y": y}, {"id": 2, "x": x + 45, "y": y}]),
                    ("touchEnd", [{"id": 2, "x": x + 45, "y": y}]),
                    ("touchMove", [{"id": 1, "x": x - 50, "y": y + 20}]),
                    ("touchEnd", []),
                ):
                    cdp.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": points})
                assert errors == [], errors
            frame.locator("#fit").click()
            expect(canvas).to_be_visible()
            page.screenshot(path=str(tmp_path / "networkgraph-touch.png"))
        finally:
            browser.close()


@pytest.mark.django_db
def test_graph_viewer_uses_snapshot_list_scope(admin_client, crawl):
    import json
    from urllib.parse import urlencode

    from django.urls import reverse
    from lxml.html import fromstring

    from archivebox.core.models import Snapshot
    from archivebox.tests.conftest import ADMIN_TEST_HOST

    parent = Snapshot.objects.create(crawl=crawl, url="https://www.djangoproject.com/", title="Django")
    child = Snapshot.objects.create(crawl=crawl, url="https://docs.python.org/3/", title="Documentation", parent_snapshot=parent)
    Snapshot.objects.create(crawl=crawl, url="https://docs.python.org/2/", title="Legacy", parent_snapshot=child)
    rules = {"field": "title", "lookup": "icontains", "value": "Documentation", "viewer": "graph"}
    schema = admin_client.get(reverse("admin:core_folder_rules"), HTTP_HOST=ADMIN_TEST_HOST).json()
    assert schema["viewers"]["graph"] == {"title": "Graph", "query": ""}
    saved = admin_client.post(
        reverse("admin:core_folder_save"),
        {"name": "Documentation", "rules": json.dumps(rules)},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert saved.status_code == 200, saved.content
    url = reverse("admin:core_snapshot_changelist")
    folder_url = url + "?" + urlencode({"folder": saved.json()["id"]})
    response = admin_client.get(folder_url, HTTP_HOST=ADMIN_TEST_HOST)
    doc = fromstring(response.content)
    assert doc.get_element_by_id("snapshot-view-toggle").value == "graph"
    assert doc.xpath('//*[@id="library-mode-menu"]//button[@value="graph" and @aria-checked="true"]/svg')
    (graph,) = doc.xpath('//iframe[@title="Graph"]/@srcdoc')
    ui = fromstring(graph).get_element_by_id("networkgraph-ui")
    assert ui.get("data-search-url") == folder_url
    assert ui.xpath('.//*[@id="plot"]/*[@id="detail"]')
    assert ui.xpath('.//*[@id="plot"]/*[@id="points"]')

    def data(scope, **params):
        result = admin_client.get(reverse("networkgraph-data"), {"search_url": scope, **params}, HTTP_HOST=ADMIN_TEST_HOST)
        assert result.status_code == 200, result.content
        return result.json()

    for scope in (folder_url, url + "?viewer=graph&q=python.org%2F3&search_mode=url"):
        catalog = data(scope, scan="catalog")
        assert [record["id"] for record in catalog["records"]] == [str(child.pk)]
        assert catalog["records"][0]["parent"] is None
        graph = data(scope, scan="overview")
        assert graph["sampled"] == 1
        assert [node["id"] for node in graph["nodes"]] == ["python.org"]
        assert graph["links"] == []
        assert list(data(scope, scan="references", id=[str(parent.pk), str(child.pk)])["sources"]) == [str(child.pk)]
        assert [c["id"] for c in data(scope, scan="catalog", domain="*.python.org")["records"]] == [str(child.pk)]


@pytest.mark.django_db(transaction=True)
def test_graph_viewer_switch_and_edit_rules(admin_user, crawl, live_server, browser_runtime, tmp_path):
    from archivebox.core.models import Folder, Snapshot

    admin = live_server.url.replace("localhost", "admin.archivebox.localhost")
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{urlsplit(admin).port}", SNAPSHOTS_PER_PAGE=1)
    root = Snapshot.objects.create(crawl=crawl, url="https://www.djangoproject.com/", title="Django")
    python_site = Snapshot.objects.create(crawl=crawl, url="https://www.python.org/", title="Python", parent_snapshot=root)
    Snapshot.objects.create(crawl=crawl, url="https://github.com/django/django", title="Repository", parent_snapshot=root)
    folder = Folder.objects.create(name="Languages", rules={"field": "title", "lookup": "exact", "value": "Python"})
    # A page can link to the address recorded after navigation. The
    # original capture still owns both the incoming and outgoing lanes.
    from archivebox.core.models import ArchiveResult
    import json

    final_url = "https://docs.djangoproject.com/en/stable/"
    ArchiveResult.objects.create(
        snapshot=root,
        plugin="redirects",
        status="succeeded",
        output_json={"original_url": root.url, "final_url": final_url, "is_redirect": True},
    )
    outputs = [(root.output_dir, "https://github.com/django/django"), (python_site.output_dir, final_url)]
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 1400, "height": 900})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(admin + "/admin/login/?next=/admin/core/snapshot/")
        page.get_by_label("Username").fill(admin_user.username)
        page.get_by_label("Password").fill("testpassword")
        page.get_by_role("button", name="Log in", exact=True).click()
        viewer = page.locator("#snapshot-view-toggle")
        viewer.select_option(label="Graph")
        frame = page.frame_locator('iframe[title="Graph"]')
        # The graph follows the full selection, even when a list page holds one row.
        expect(frame.locator("#metrics b").first).to_have_text("3")
        expect(frame.locator("#plot canvas")).to_be_visible()
        expect(frame.locator("#scope")).to_contain_text("Entire collection")
        expect(frame.locator("#metrics")).to_contain_text("cluster")
        expect(frame.locator("#caption")).to_contain_text("2 / 2 connections")
        expect(frame.locator(".site")).to_have_count(3)
        page.screenshot(path=tmp_path / "graph-list.png")
        frame.locator('.site[title^="github.com"]').click()
        expect(frame.locator(".pageNode").first).to_be_visible()
        expect(frame.locator("#scope")).to_contain_text("github.com")
        assert "zoom=github.com" in page.url
        node = frame.locator(".pageNode").first
        node.click()
        expect(frame.locator("#caption")).to_contain_text("github.com/django/django")
        node.dblclick()
        expect(frame.locator("#story")).to_have_text("Repository")
        expect(frame.locator('#detail .pageNode[title^="www.djangoproject.com/"]')).to_contain_text("Django")
        expect(frame.locator(".laneTitle").first).to_have_text("1 inlink to this URL found via crawl")
        frame.get_by_role("button", name="Back", exact=True).click()
        expect(frame.locator(".pageNode").first).to_be_visible()
        expect(frame.locator("#metrics")).to_contain_text("3 snapshots")
        search = page.locator("#changelist-search").get_by_role("combobox")
        search.fill("domain:github.com")
        search.press("Enter")
        expect(frame.locator("#metrics b").first).to_have_text("1")
        expect(frame.locator("#detail .site")).to_contain_text("github.com")
        row = page.locator(f'.folder-row[data-folder-id="{folder.pk}"]')
        row.hover()
        row.get_by_role("button", name="Actions for Languages").click()
        row.get_by_role("menuitem", name="Edit Rules").click()
        dialog = page.locator("#folder-dialog")
        dialog.get_by_label("Viewer", exact=True).select_option(label="Graph")
        expect(dialog.locator(".folder-viewer-filter")).to_be_hidden()
        page.screenshot(path=tmp_path / "graph-rules.png")
        dialog.get_by_role("button", name="Save folder").click()
        expect(dialog).to_be_hidden()
        row.locator("a.folder-link").click()
        page.wait_for_url(f"**?folder={folder.pk}*")
        expect(viewer).to_have_value("graph")
        expect(frame.locator("#metrics b").first).to_have_text("1")
        expect(frame.locator("#detail .site")).to_contain_text("python.org")
        expect(page.locator(".messagelist .warning")).to_have_count(0)
        page.screenshot(path=tmp_path / "graph-folder.png")
        viewer.select_option(label="List")
        expect(page.locator('iframe[title="Graph"]')).to_have_count(0)
        expect(page.locator("#result_list tbody")).to_contain_text("Python")
        page.set_viewport_size({"width": 390, "height": 844})
        page.locator(".snapshot-mobile-mode").click()
        page.screenshot(path=tmp_path / "graph-menu.png")
        page.get_by_role("menuitemradio", name="Graph", exact=True).click()
        expect(frame.locator("#metrics b").first).to_have_text("1")
        expect(frame.locator("#detail .site")).to_contain_text("python.org")
        assert require(page.locator('iframe[title="Graph"]').bounding_box())["width"] >= 380
        page.screenshot(path=tmp_path / "graph-mobile.png")
        page.goto(admin + f"/admin/graph/?snapshot={root.pk.hex}")
        expect(frame.locator("#story")).to_have_text("Django")
        expect(frame.locator(".laneTitle").last).to_have_text("2 outlinks found via crawl")
        # The canvas draws one arrow per connection. Check the direction and
        # exact URL of each edge on the rendered buttons, independent of layout.
        connections = frame.get_by_role("img", name="Connections", exact=True)
        pages = frame.locator("#detail .pageNode")
        edges = "buttons => buttons.flatMap(b => b.graphNode.arcs.map(e => [e.a.key, e.b.key])).sort()"
        expect(connections).to_be_visible()
        expect(pages).to_have_count(2)
        assert pages.evaluate_all(edges) == [["root", "https://github.com/django/django"], ["root", python_site.url]]
        page.screenshot(path=tmp_path / "graph-snapshot.png")

        for directory, destination in outputs:
            output = directory / "parse_dom_outlinks"
            output.mkdir(parents=True, exist_ok=True)
            (output / "urls.jsonl").write_text(json.dumps({"type": "Snapshot", "url": destination}) + "\n")
        page.set_viewport_size({"width": 1400, "height": 900})
        page.reload()
        expect(frame.locator("#story")).to_have_text("Django")
        expect(frame.locator(".laneTitle").first).to_have_text("1 inlink to this URL found")
        expect(frame.locator(".laneTitle").first).to_have_attribute("title", "Incoming · 0 archived · 0 index only")
        expect(frame.locator(".laneTitle").last).to_have_text("1 outlink found")
        expect(frame.locator(".redirectCount")).to_have_text("1 via redirect")
        # The saved link back to the final URL belongs to the original Django capture.
        expect(connections).to_be_visible()
        expect(pages).to_have_count(2)
        assert pages.evaluate_all(edges) == [[python_site.url, "root"], ["root", "https://github.com/django/django"]]
        page.screenshot(path=tmp_path / "graph-links.png")
        assert errors == []
        browser.close()
    folder.refresh_from_db()
    assert folder.rules is not None
    assert folder.rules["viewer"] == "graph"
