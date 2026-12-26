"""The action toolbar renders its final controls before JavaScript starts."""

from archivebox.tests import require
import pytest
from django.urls import reverse
from lxml.html import fromstring

from archivebox.tests.conftest import ADMIN_TEST_HOST


@pytest.mark.django_db
def test_snapshot_action_toolbar_is_server_rendered(admin_client, snapshot):
    response = admin_client.get(reverse("admin:core_snapshot_changelist"), HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    document = fromstring(response.content)
    toolbar = document.xpath('//div[contains(concat(" ", @class, " "), " actions-top ")]')[0]
    buttons = toolbar.xpath('.//div[@class="action-buttons"]')
    assert len(buttons) == 1
    assert "hidden" in buttons[0].attrib  # There are no selected rows on first paint.
    assert toolbar.xpath('.//select[@name="action"]/ancestor::*[@hidden]')
    assert toolbar.xpath('.//button[@name="index"]/ancestor::*[@hidden]')
    assert buttons[0].xpath('.//select[@class="action-rearchive-select"]/option[@value="update_snapshots"]')
    assert buttons[0].xpath('.//button[@data-share-bulk="set_snapshot_permissions"]')
    assert toolbar.xpath('.//span[contains(@class, "actions-tags-with-buttons")][@hidden]/button[@name="add_tags"]')
    assert toolbar.xpath('.//input[@class="tag-inline-input"]/@placeholder') == ["Edit tags..."]


@pytest.mark.django_db(transaction=True)
def test_snapshot_action_toolbar_in_browser(live_server, browser_runtime, admin_user, crawl):
    from playwright.sync_api import expect, sync_playwright

    from archivebox.core.models import Folder, Snapshot, Tag

    from urllib.parse import urlsplit
    from archivebox.machine.models import Machine

    machine = Machine.current()
    machine.config = {**machine.config, "BASE_URL": f"http://archivebox.localhost:{urlsplit(live_server.url).port}"}
    machine.save(update_fields=["config"])
    admin_url = live_server.url.replace("localhost", "admin.archivebox.localhost")
    tags = [Tag.objects.create(name=name) for name in ("research", "software-engineering", "read-later", "long-term-reference")]
    snapshot = None
    for index in range(50):
        snapshot = Snapshot.objects.create(
            url=f"https://example.com/article/{index}",
            title=f"Saved article {index}",
            crawl=crawl,
            status="sealed",
        )
        snapshot.tags.set(tags)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(f"{admin_url}/admin/login/")
        page.locator("#id_username").fill(admin_user.username)
        page.locator("#id_password").fill("testpassword")
        page.locator('input[type="submit"]').click()
        cdp = page.context.new_cdp_session(page)
        cdp.send("Performance.enable")
        before_layouts = {item["name"]: item["value"] for item in cdp.send("Performance.getMetrics")["metrics"]}["LayoutCount"]
        page.goto(f"{admin_url}/admin/core/snapshot/")
        # Fifty tag rows must not each force a full-table layout, either during
        # initialization or from dimension observers on the first rendered frame.
        page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        after_layouts = {item["name"]: item["value"] for item in cdp.send("Performance.getMetrics")["metrics"]}["LayoutCount"]
        assert after_layouts - before_layouts < 20, "Tag rows forced repeated table layouts"
        print(
            "list navigation timings",
            page.evaluate("""() => {
            const n = performance.getEntriesByType('navigation')[0];
            return {ttfb: n.responseStart - n.requestStart, domReadyWork: n.domContentLoadedEventEnd - n.domContentLoadedEventStart, loaded: n.loadEventEnd};
        }"""),
        )
        expect(page.locator("#result_list tbody tr")).to_have_count(50)
        expect(page.locator('.actions-top select[name="action"]')).to_be_hidden()
        expect(page.locator('.actions-top button[name="index"]')).to_be_hidden()
        expect(page.locator(".actions-top .action-buttons")).to_be_hidden()
        page.locator("input.action-select").first.check()
        expect(page.locator(".actions-top .action-buttons")).to_be_visible()
        expect(page.locator(".action-rearchive-select")).to_have_count(1)
        expect(page.locator('.actions-tags button[name="add_tags"]')).to_be_visible()
        for width in (1280, 768, 390, 1280):
            page.set_viewport_size({"width": width, "height": 900})
            controls = page.locator(".actions-top .action-buttons .button:visible")
            heights = controls.evaluate_all("controls => controls.map(control => control.getBoundingClientRect().height)")
            assert len(heights) >= 4 and min(heights) >= 32 and max(heights) - min(heights) <= 1, (width, heights)
            group = page.locator(".actions-top .actions-tags-with-buttons")
            toggle = page.get_by_role("button", name="Edit tags", exact=True)
            if width < 768:
                expect(group).to_be_hidden()
                toggle.click()
            expect(group).to_be_visible()
            # The tag field and +/- buttons share the group's border.
            tag_parts = group.locator(":is(.tag-editor-container, button):visible")
            group_height = group.evaluate("node => node.clientHeight")
            assert tag_parts.evaluate_all("parts => parts.map(part => part.getBoundingClientRect().height)") == [group_height] * 3
            right = group.evaluate("node => node.getBoundingClientRect().right")
            remove_right = group.get_by_role("button", name="Remove tags").evaluate("node => node.getBoundingClientRect().right")
            assert abs(right - remove_right - 1) <= 1, (width, right, remove_right)
            if width < 768:
                toggle.click()
                expect(group).to_be_hidden()
        page.locator("[data-share-bulk]").click()
        page.get_by_role("menuitemradio", name="Private").click()
        with page.expect_navigation():
            page.locator("[data-share-save]").click()
        expect(page.locator("#result_list tbody tr")).to_have_count(50)
        page.locator("input.action-select").first.check()
        page.once("dialog", lambda dialog: dialog.dismiss())
        page.locator(".action-rearchive-select").select_option("overwrite_snapshots")
        expect(page.locator(".action-rearchive-select")).to_have_value("")
        row = page.locator("#result_list tbody tr").first
        toggle = row.locator(".library-tags-toggle")
        for width in (1600, 1280, 390, 1280):
            page.set_viewport_size({"width": width, "height": 900})
            expect(row.locator(".tag-pill")).to_have_count(4)
            if width <= 1500:
                if toggle.is_visible():
                    toggle.click()
                    expect(toggle).to_have_attribute("aria-expanded", "true")
                    expect(row.locator(".tag-pill:visible")).to_have_count(4)
                    toggle.click()
                    expect(toggle).to_have_attribute("aria-expanded", "false")
                row.locator(".tag-inline-input-sm").focus()
                expect(row.locator(".tag-pill:visible")).to_have_count(4)
                editor = page.get_by_role("combobox", name="Search snapshots")
                editor.focus()
                editor.press("Escape")
            thumbnail = row.locator(".snapshot-thumbnail")
            if require(thumbnail.bounding_box())["height"] <= 64:
                expect(thumbnail.locator(".snapshot-thumbnail-caption").first).to_be_hidden()
                letter = thumbnail.locator(".snapshot-thumbnail-initial").bounding_box()
                box = thumbnail.bounding_box()
                assert box is not None
                assert letter is not None
                assert letter["y"] >= box["y"] and letter["y"] + letter["height"] <= box["y"] + box["height"]
        tag_input = row.locator(".tag-inline-input-sm")
        tag_input.fill("new-test-tag")
        tag_input.press("Enter")
        expect(row.locator('.tag-pill[data-tag="new-test-tag"]')).to_be_visible()
        row.locator('.tag-pill[data-tag="new-test-tag"] .tag-remove-btn').click()
        expect(row.locator('.tag-pill[data-tag="new-test-tag"]')).to_have_count(0)
        navigation_start = page.evaluate("performance.timeOrigin")
        page.get_by_role("button", name="Create folder", exact=True).click()
        page.get_by_role("menuitem", name="New folder", exact=True).click()
        page.locator("#folder-name").fill("New sidebar folder")
        page.get_by_role("button", name="Save folder", exact=True).click()
        expect(page.locator(".folder-tree")).to_contain_text("New sidebar folder")
        assert page.evaluate("performance.timeOrigin") == navigation_start
        expect(page.locator("input.action-select").first).to_be_checked()
        page.locator('.folder-row[data-folder-name="New sidebar folder"]').hover()
        page.get_by_role("button", name="Add folder in New sidebar folder", exact=True).click()
        page.locator("#folder-name").fill("Sidebar child")
        page.get_by_role("button", name="Save folder", exact=True).click()
        expect(page.locator(".folder-tree")).to_contain_text("Sidebar child")
        expect(page.get_by_role("button", name="Add folder in New sidebar folder", exact=True)).to_be_visible()
        assert page.evaluate("performance.timeOrigin") == navigation_start
        browser.close()
    assert snapshot is not None
    snapshot.refresh_from_db()
    assert snapshot.permissions == "private"
    assert snapshot.status == "sealed"
    assert set(snapshot.tags.values_list("name", flat=True)) == {tag.name for tag in tags}
    assert Folder.objects.get(name="Sidebar child").parent_id == Folder.objects.get(name="New sidebar folder").pk


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("drag_source", ["preview", "title", "whitespace", "all"])
def test_streamed_search_rows_drag_checked_snapshots(live_server, browser_runtime, admin_user, crawl, drag_source):
    from pathlib import Path
    from urllib.parse import urlsplit

    from playwright.sync_api import expect, sync_playwright

    from archivebox.core.models import ArchiveResult, Folder, Snapshot
    from archivebox.machine.models import Machine

    machine = Machine.current()
    machine.config = {**machine.config, "BASE_URL": f"http://archivebox.localhost:{urlsplit(live_server.url).port}"}
    machine.save(update_fields=["config"])
    folder = Folder.objects.create(name="Dragged results")
    snapshots = []
    png = (Path(__file__).parents[1] / "templates/static/archive.png").read_bytes()
    for index in range(3):
        snapshot = Snapshot.objects.create(
            url=f"https://example.com/streamed/{index}",
            title=f"Streamed capture {index}",
            crawl=crawl,
            status="sealed",
            config={"PERMISSIONS": "public"},
        )
        output = Path(snapshot.output_dir) / "screenshot/screenshot.png"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(png)
        ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin="screenshot",
            hook_name="on_Snapshot__50_screenshot.js",
            status="succeeded",
            output_str="screenshot/screenshot.png",
            output_size=len(png),
            output_files={"screenshot.png": {"size": len(png), "mimetype": "image/png"}},
        )
        snapshots.append(snapshot)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 1600, "height": 900})
        admin_url = live_server.url.replace("localhost", "admin.archivebox.localhost")
        page.goto(f"{admin_url}/admin/login/?next=/admin/core/snapshot/")
        page.locator("#id_username").fill(admin_user.username)
        page.locator("#id_password").fill("testpassword")
        page.get_by_role("button", name="Log in", exact=True).click()
        original_form = page.locator("#changelist-form").element_handle()
        page.locator('#changelist-search [role="combobox"]').fill("meta:Streamed")
        with page.expect_response(lambda response: urlsplit(response.url).path == "/admin/core/snapshot/search-stream/") as search_response:
            page.locator('#changelist-search [role="combobox"]').press("Enter")
        assert search_response.value.ok
        page.wait_for_function("oldForm => !oldForm.isConnected", arg=original_form)
        expect(page.locator("#result_list tbody tr")).to_have_count(3)
        source = page.locator("#result_list tbody tr").filter(has_text="Streamed capture 0")
        expect(source).to_have_attribute("draggable", "true")
        # Crossing the mobile breakpoint disables both freshly streamed rows
        # and folders, then restores the same desktop move flow below.
        page.set_viewport_size({"width": 390, "height": 844})
        expect(source).to_have_attribute("draggable", "false")
        expect(page.locator(f'.folder-row[data-folder-id="{folder.pk}"]')).to_have_attribute("draggable", "false")
        page.set_viewport_size({"width": 1600, "height": 900})
        expect(source).to_have_attribute("draggable", "true")
        expect(page.locator(f'.folder-row[data-folder-id="{folder.pk}"]')).to_have_attribute("draggable", "true")
        for snapshot in snapshots[:2]:
            page.locator(f'input.action-select[value="{snapshot.pk}"]').check()
        if drag_source == "all":
            page.locator(".action-total-select").click()
            expect(page.locator("input.select-across")).to_have_value("1")
            expect(page.locator("input.action-select:checked")).to_have_count(3)
        target = page.locator(f'.folder-row[data-folder-id="{folder.pk}"]')
        if drag_source == "preview":
            image = source.locator(".field-preview_icon img.screenshot-thumbnail")
            expect(image).to_be_visible()
            expect(image).to_have_js_property("complete", True)
            assert image.evaluate("image => image.naturalWidth") > 0
            source.locator(".field-preview_icon").drag_to(target)
        elif drag_source in ("title", "all"):
            source.locator(".field-title_str").drag_to(target)
        else:
            box = source.bounding_box()
            assert box is not None
            source.drag_to(target, source_position={"x": box["width"] - 3, "y": box["height"] / 2})
        moved = 3 if drag_source == "all" else 2
        expect(page.locator(".messagelist")).to_contain_text(f"Moved {moved} snapshot(s) to Dragged results")
        browser.close()
    assert set(Snapshot.objects.filter(folder=folder).values_list("pk", flat=True)) == {snapshot.pk for snapshot in snapshots[:moved]}
    if moved < 3:
        assert Snapshot.objects.get(pk=snapshots[2].pk).folder_id is None


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("crawl_action", ["crawl_outlinks", "crawl_entire_domain"])
@pytest.mark.parametrize("width", [390, 820, 1440])
def test_crawl_actions_prefill_selected_snapshots(live_server, browser_runtime, admin_user, crawl, crawl_action, width):
    from urllib.parse import urlsplit

    from playwright.sync_api import expect, sync_playwright

    from archivebox.core.models import Snapshot, Tag
    from archivebox.crawls.models import Crawl
    from archivebox.machine.models import Machine

    machine = Machine.current()
    machine.config.update(BASE_URL=live_server.url, SERVER_SECURITY_MODE="safe-onedomain-nojsreplay")
    machine.save(update_fields=["config"])
    urls = [
        "https://news.ycombinator.com/item?id=50730738",
        "https://news.ycombinator.com/newest",
        "https://blog.cloudflare.com/project-quantum-leap/",
    ]
    snapshots = [Snapshot.objects.create(crawl=crawl, url=url, status="sealed") for url in urls]
    tag = Tag.objects.create(name="crawl-selection")
    for snapshot in snapshots:
        snapshot.tags.add(tag)
    counts = (Crawl.objects.count(), Snapshot.objects.count())
    expected_urls = (
        urls
        if crawl_action == "crawl_outlinks"
        else [
            "https://news.ycombinator.com/",
            "https://news.ycombinator.com/sitemap.xml",
            "https://blog.cloudflare.com/",
            "https://blog.cloudflare.com/sitemap.xml",
        ]
    )
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": width, "height": 900})
        page.goto(live_server.url + reverse("admin:login"))
        page.locator("#id_username").fill(admin_user.username)
        page.locator("#id_password").fill("testpassword")
        page.get_by_role("button", name="Log in").click()
        for route, selected_ids, scope in (
            (reverse("admin:core_snapshot_changelist"), [s.pk for s in snapshots], "#changelist-form"),
            (reverse("admin:grid"), [s.pk for s in snapshots], "#changelist-form"),
            (reverse("admin:crawls_crawl_change", args=[crawl.pk]), [s.pk for s in snapshots], ".snapshot-changelist-widget"),
            (reverse("admin:core_tag_changelist"), [tag.pk], "#changelist-form"),
        ):
            page.goto(live_server.url + route)
            # The existing crawl page auto-expands progress; collapse it as a
            # user would before interacting with the embedded mobile list.
            progress = page.locator("#progress-collapse")
            if progress.get_attribute("aria-expanded") == "true":
                progress.click()
            page.evaluate("localStorage.setItem('archivebox_add_form_state', JSON.stringify({max_urls: '1', 'depth:0': true}))")
            panel = page.locator(scope)
            for selected_id in selected_ids:
                panel.locator(f'input.action-select[value="{selected_id}"]').check()
            action = panel.get_by_role("combobox", name="Re-Archive", exact=True)
            options = action.locator("option:not([hidden])").all_text_contents()
            assert [option.strip() for option in options[:2]] == ["🕸️ Crawl outlinks", "🌐 Crawl entire domain"]
            action.select_option(crawl_action)
            expect(page.locator("#add-form")).to_be_visible()
            assert urlsplit(page.url).path == reverse("add")
            expect(page.locator('#add-form [name="url"]')).not_to_have_value("")
            assert set(page.locator('#add-form [name="url"]').input_value().splitlines()) == set(expected_urls)
            expect(page.locator(f'#add-form [name="depth"][value="{4 if crawl_action == "crawl_entire_domain" else 1}"]')).to_be_checked()
            expect(page.locator('#add-form [name="max_urls"]')).to_have_value("1000" if crawl_action == "crawl_entire_domain" else "100")
            expect(page.locator("#id_max_urls")).to_have_value("1000" if crawl_action == "crawl_entire_domain" else "100")
            assert page.locator('#add-form [name="url_filters_only_new"]').is_checked() is (crawl_action == "crawl_entire_domain")
            if crawl_action == "crawl_entire_domain":
                expect(page.locator('#add-form [name="url_filters_same_domain_only"]')).to_be_checked()
                expect(page.locator('#add-form [name="url_filters_subpaths_only"]')).not_to_be_checked()
                expect(page.locator('#add-form [name="permissions"]')).to_have_value("private")
                expect(page.locator("#add-form [data-share-add]")).to_contain_text("Private")
                expect(page.locator('#add-form [name="crawl_timeout"]')).to_have_value("3600")
                expect(page.locator("#id_crawl_timeout")).to_have_value("1")
                expect(page.locator("#id_crawl_timeout").locator("..").locator("select")).to_have_value("h")
                expect(page.locator('#add-form [name="crawl_max_concurrent_snapshots"]')).to_have_value("2")
        browser.close()
    assert (Crawl.objects.count(), Snapshot.objects.count()) == counts


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("crawl_action", ["crawl_outlinks", "crawl_entire_domain"])
def test_crawl_actions_include_all_matching_pages(admin_client, admin_user, crawl, crawl_action):
    from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME

    from archivebox.core.models import Folder, Snapshot
    from archivebox.crawls.models import Crawl

    folder = Folder.objects.create(name="Bulk crawl", created_by=admin_user)
    snapshots = [
        Snapshot.objects.create(crawl=crawl, folder=folder, url=f"https://news.ycombinator.com/item?id={index}") for index in range(1200)
    ]
    Snapshot.objects.create(crawl=crawl, url="https://unselected.test/article")
    before = Crawl.objects.count()
    response = admin_client.post(
        reverse("admin:core_snapshot_changelist") + f"?folder={folder.pk.hex}",
        {"action": crawl_action, ACTION_CHECKBOX_NAME: [str(snapshots[0].pk)], "select_across": "1"},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 200
    assert Crawl.objects.count() == before
    payload = response.context_data["add_input"]
    assert response.context_data["add_url"].split("?", 1)[0] == reverse("add")
    expected = (
        {s.url for s in snapshots}
        if crawl_action == "crawl_outlinks"
        else {"https://news.ycombinator.com/", "https://news.ycombinator.com/sitemap.xml"}
    )
    assert set(payload["text"].splitlines()) == expected
    assert len(payload["text"].splitlines()) == len(expected)


@pytest.mark.django_db(transaction=True)
def test_crawl_entire_domain_normalizes_and_deduplicates_roots(admin_client, crawl):
    from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME

    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl

    urls = [
        "http://NEWS.YCOMBINATOR.COM/item?id=50730738#comments",
        "https://news.ycombinator.com/newest",
        "https://news.ycombinator.com/sitemap.xml",
        "https://münchen.de/über",
        "https://xn--mnchen-3ya.de/another",
        "http://[2606:4700:4700::1111]:8443/article?x=1",
    ]
    snapshots = [Snapshot.objects.create(crawl=crawl, url=url) for url in urls]
    response = admin_client.post(
        reverse("admin:core_snapshot_changelist"),
        {"action": "crawl_entire_domain", ACTION_CHECKBOX_NAME: [str(s.pk) for s in snapshots]},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 200
    assert not Crawl.objects.exclude(pk=crawl.pk).exists()
    payload = response.context_data["add_input"]
    assert set(payload["text"].splitlines()) == {
        "https://news.ycombinator.com/",
        "https://news.ycombinator.com/sitemap.xml",
        "https://xn--mnchen-3ya.de/",
        "https://xn--mnchen-3ya.de/sitemap.xml",
        "http://[2606:4700:4700::1111]:8443/",
        "https://[2606:4700:4700::1111]:8443/sitemap.xml",
    }
    assert len(payload["text"].splitlines()) == 6
    patterns = Crawl.split_filter_patterns(payload["fields"]["url_filters_allowlist"])
    assert all(crawl.url_passes_compiled_filters(url, allowlist=patterns, denylist=[]) for url in payload["text"].splitlines())
    assert not crawl.url_passes_compiled_filters("https://news.ycombinator.com.evil.test/", allowlist=patterns, denylist=[])
