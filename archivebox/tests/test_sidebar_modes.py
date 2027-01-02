"""Shared library navigation uses real snapshot metadata and public permissions."""

from archivebox.tests import require
import pytest
from django.test import Client

from archivebox.core.models import ArchiveResult, Folder, Snapshot, Tag
from archivebox.crawls.models import Crawl
from archivebox.machine.models import Machine
from archivebox.personas.models import Persona
from archivebox.tests.conftest import ADMIN_TEST_HOST, API_TEST_HOST, WEB_TEST_HOST, browser_loopback_get, set_machine_config


@pytest.fixture
def sidebar_data(admin_user):
    Machine.from_json({"config": {"PUBLIC_INDEX": True, "SNAPSHOTS_PER_PAGE": 2}})
    folder = Folder.objects.create(name="Research")
    crawl = Crawl.objects.create(created_by=admin_user, urls="https://google.co.uk/")
    pages = [
        Snapshot.objects.create(crawl=crawl, url=url, config={"PERMISSIONS": permission}, folder=folder)
        for url, permission in [
            ("https://google.co.uk/", "public"),
            ("https://news.google.co.uk/article", "public"),
            ("https://www.news.google.co.uk/article", "public"),
            ("https://archive.org/", "public"),
            ("https://secret.invalid/", "private"),
            ("https://python.org/", "unlisted"),
        ]
    ]
    # Start with exactly the tags whose visibility and order this test checks.
    Tag.objects.all().delete()
    research = Tag.objects.create(name="Research & notes")
    other = Tag.objects.create(name="Other")
    secret = Tag.objects.create(name="Secret tag")
    for page in pages[:3]:
        page.tags.add(research)
    pages[3].tags.add(other)
    for page in pages[4:]:
        page.tags.add(secret)
    return pages, research, folder


@pytest.mark.django_db
def test_sidebar_modes_and_public_scope(admin_client, sidebar_data):
    from archivebox.tests.test_snapshot_exports import exported_ids

    pages, tag, _folder = sidebar_data
    client = Client()
    for browser, host, path, public in [
        (admin_client, ADMIN_TEST_HOST, "/admin/core/snapshot/", False),
        (client, WEB_TEST_HOST, "/public/", True),
    ]:
        response = browser.get(path, {"sidebar": "tags"}, HTTP_HOST=host)
        assert response.status_code == 200
        assert response.context["sidebar_mode"] == "tags"
        names = {entry["name"] for entry in response.context["sidebar_entries"]}
        assert names == ({"Research & notes", "Other"} if public else {"Research & notes", "Other", "Secret tag"})
        response = browser.get(path, {"sidebar": "domains"}, HTTP_HOST=host)
        assert response.status_code == 200
        names = {entry["name"] for entry in response.context["sidebar_entries"]}
        assert names == ({"google.co.uk", "archive.org"} if public else {"google.co.uk", "archive.org", "secret.invalid", "python.org"})
        for params in [{"sidebar": "tags", "tag": tag.pk}, {"sidebar": "domains", "domain": "*.google.co.uk"}]:
            response = browser.get(path, params, HTTP_HOST=host)
            assert response.status_code == 200
            if public:
                ids = {obj.pk for obj in response.context["object_list"]}
                second = browser.get(path, {**params, "page": 2}, HTTP_HOST=host)
                ids.update(obj.pk for obj in second.context["object_list"])
            else:
                ids = set(response.context["cl"].queryset.values_list("pk", flat=True))
            assert ids == {page.pk for page in pages[:3]}
            export_path = "/api/v1/core/snapshots/export/csv" if public else "/admin/core/snapshot/export.csv"
            exported = browser.get(export_path, params, HTTP_HOST=API_TEST_HOST if public else host)
            assert exported.status_code == 200
            assert exported_ids(exported, "csv") == {str(page.pk) for page in pages[:3]}
        if public:
            html = response.content.decode()
            assert "data-move-url=" not in html
            assert 'class="folder-new' not in html
            assert 'class="folder-edit' not in html
    Folder.objects.all().delete()
    response = client.get("/public/", HTTP_HOST=WEB_TEST_HOST)
    assert response.status_code == 200
    assert b'id="folder-sidebar"' in response.content


@pytest.mark.django_db
def test_sidebar_names_are_display_only(admin_client, sidebar_data):
    from urllib.parse import parse_qs, urlsplit

    from lxml import html

    from archivebox.exports.queryset import normalize_export_query

    pages, tag, folder = sidebar_data
    folder.name = "📁 C++ / R&D #1"
    folder.save()
    path = "/admin/core/snapshot/"
    for mode, scope, pk, label in [
        ("folders", "folder", folder.pk, folder.name),
        ("tags", "tag", tag.pk, tag.name),
        ("domains", "domain", "*.google.co.uk", "google.co.uk"),
    ]:
        for browser, host, base in [(admin_client, ADMIN_TEST_HOST, path), (Client(), WEB_TEST_HOST, "/public/")]:
            response = browser.get(base, {"sidebar": mode}, HTTP_HOST=host)
            doc = html.fromstring(response.content.decode())
            links = doc.xpath('//*[@id="folder-sidebar"]//a[contains(@class, "library-link")]/@href')
            params = next(q for href in links if (q := parse_qs(urlsplit(href).query)).get(scope) == [str(pk)])
            name = f"{scope}_label"
            assert params[name] == [label]
            assert name not in normalize_export_query(params)
            params[name] = ["wrong", "ignored&folder=other"]
            response = browser.get(base, params, HTTP_HOST=host)
            assert response.status_code == 200
            expected = pages if scope == "folder" else pages[:3]
            if host == WEB_TEST_HOST:
                expected = expected[:4]
                results = list(response.context["object_list"])
                if response.context["page_obj"].has_next():
                    second = browser.get(base, {**params, "page": 2}, HTTP_HOST=host)
                    results.extend(second.context["object_list"])
            else:
                results = response.context["cl"].queryset
                assert response.context["cl"].pagination_pending
                footer = browser.get(base, params, HTTP_HOST=host, HTTP_X_ARCHIVEBOX_SEARCH_FRAGMENT="pagination")
                assert footer.status_code == 200 and footer.context["cl"].display_result_count == len(expected)
            assert {obj.pk for obj in results} == {obj.pk for obj in expected}
            assert name not in response.context["sidebar_root_query"]
            assert "ignored" not in html.fromstring(response.content).get_element_by_id("searchbar").get("placeholder", "")


@pytest.mark.django_db
def test_snapshot_search_placeholder_uses_sidebar_selection(admin_client, sidebar_data):
    from lxml import html

    _pages, tag, folder = sidebar_data
    secret = Tag.objects.get(name="Secret tag")
    for browser, host, path, public in (
        (admin_client, ADMIN_TEST_HOST, "/admin/core/snapshot/", False),
        (Client(), WEB_TEST_HOST, "/public/", True),
    ):
        for params, expected in (
            ({}, "Search snapshots..."),
            ({"sidebar": "tags"}, "Search snapshots..."),
            ({"folder": folder.pk}, "Search in 📂 Research..."),
            ({"domain": "*.google.co.uk", "sidebar": "domains"}, "Search in 🌐 google.co.uk..."),
            ({"tag": tag.pk, "sidebar": "tags"}, "Search in 🏷️ Research & notes..."),
            ({"tag": tag.pk, "folder": folder.pk}, "Search snapshots..."),
            ({"q": "title:research"}, "Search snapshots..."),
            ({"tag": secret.pk}, "Search snapshots..." if public else "Search in 🏷️ Secret tag..."),
        ):
            response = browser.get(path, params, HTTP_HOST=host)
            assert response.status_code == 200
            doc = html.fromstring(response.content.decode(response.charset))
            assert doc.xpath('//*[@id="searchbar"]/@placeholder') == [expected]
            assert doc.xpath('//*[@id="changelist-search"]//*[@role="combobox"]/@data-placeholder') == [expected]
            if not params:
                (footer,) = doc.xpath('//*[@id="changelist-search"]//*[@class="menu-foot"]')
                assert footer.xpath(".//code/text()") == ["()", "AND", "OR", "~", '""']
                keys, escape = footer.xpath('./span[@class="key-tip"]')
                assert keys.xpath("kbd/text()") == ["↑", "↓", "Tab"]
                assert keys.text_content().strip() == "↑ ↓ Tab Select"
                assert escape.text_content() == "Esc close"
        if not public:
            response = browser.get(
                path,
                {"q": "title:research", "folder": folder.pk},
                HTTP_HOST=host,
                HTTP_X_ARCHIVEBOX_SEARCH_ROWS="start",
            )
            assert response.status_code == 200
            doc = html.fromstring(response.content.decode(response.charset))
            assert doc.xpath('//*[@id="searchbar"]/@placeholder') == ["Search in 📂 Research..."]


@pytest.mark.django_db(transaction=True)
def test_sidebar_modes_in_browser(live_server, admin_user, browser_runtime, tmp_path):
    from urllib.parse import parse_qs, urlsplit

    from playwright.sync_api import expect, sync_playwright

    set_machine_config(BASE_URL=f"http://archivebox.localhost:{urlsplit(live_server.url).port}", PUBLIC_INDEX=True, SNAPSHOTS_PER_PAGE=50)
    Folder.objects.get_or_create(name="📥 Inbox")
    initial_roots = Folder.objects.filter(parent=None).count()
    research = Folder.objects.create(name="Research")
    folders = {
        "Web archiving": Folder.objects.create(name="Web archiving", parent=research),
        "Python & Django": Folder.objects.create(name="Python & Django", parent=research),
        "Self-hosting": Folder.objects.create(name="Self-hosting"),
        "Read later": Folder.objects.create(name="Read later"),
    }
    Tag.objects.bulk_create([Tag(name=f"z-scroll-{index:03}") for index in range(120)])
    crawl = Crawl.objects.create(created_by=admin_user, urls="https://archivebox.io/")
    persona_crawls = [
        Crawl.objects.create(
            created_by=admin_user,
            urls="https://archivebox.io/",
            persona=Persona.objects.create(name=name, created_by=admin_user),
        )
        for name in ("ArchiveBox Documentation Profile", "Browser Research", "Reference Library")
    ]
    records = [
        ("https://archivebox.io/", "ArchiveBox — Open source web archiving", "Web archiving", ["archiving", "self-hosted"]),
        ("https://docs.archivebox.io/", "ArchiveBox documentation", "Web archiving", ["archiving", "documentation"]),
        ("https://github.com/ArchiveBox/ArchiveBox", "ArchiveBox / ArchiveBox", "Web archiving", ["archiving", "open-source"]),
        ("https://developer.mozilla.org/en-US/docs/Web/API", "Web APIs | MDN", "Read later", ["documentation", "web-platform"]),
        ("https://www.djangoproject.com/", "Django: The web framework for perfectionists", "Python & Django", ["python", "web-platform"]),
        ("https://docs.djangoproject.com/en/5.2/", "Django documentation", "Python & Django", ["python", "documentation"]),
        ("https://docs.python.org/3/library/asyncio.html", "asyncio — Asynchronous I/O", "Python & Django", ["python", "read-later"]),
        ("https://python.org/", "Welcome to Python.org", "Python & Django", ["python", "open-source"]),
        ("https://www.home-assistant.io/", "Home Assistant", "Self-hosting", ["self-hosted", "home-lab"]),
        ("https://www.truenas.com/docs/", "TrueNAS documentation", "Self-hosting", ["home-lab", "documentation"]),
        ("https://en.wikipedia.org/wiki/Web_archiving", "Web archiving — Wikipedia", "Read later", ["archiving", "read-later"]),
    ]
    for index, (url, title, folder, names) in enumerate(records):
        snapshot = Snapshot.objects.create(
            crawl=persona_crawls[index] if index < 2 else crawl,
            url=url,
            title=title,
            folder=folders[folder],
            config={"PERMISSIONS": "public"},
        )
        snapshot.tags.set([Tag.objects.get_or_create(name=name)[0] for name in names])
        if url == "https://www.djangoproject.com/":
            ArchiveResult.objects.create(
                snapshot=snapshot,
                plugin="favicon",
                status=ArchiveResult.StatusChoices.SUCCEEDED,
                output_str="missing.ico",
                output_files={"favicon/missing.ico": {"size": 1}},
            )
    Snapshot.objects.create(crawl=persona_crawls[2], url="https://www.archivebox.io/", config={"PERMISSIONS": "public"})
    empty = Tag.objects.create(name="unused-tag")
    secret = Snapshot.objects.create(crawl=crawl, url="https://www.rfc-editor.org/rfc/rfc9001.html", config={"PERMISSIONS": "private"})
    secret.tags.add(Tag.objects.create(name="private-only"))
    origin = live_server.url.replace("localhost", "admin.archivebox.localhost")
    evidence = tmp_path
    python_tag_id = Tag.objects.get(name="python").pk
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 1440, "height": 1000}, device_scale_factor=1)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(f"{origin}/admin/login/?next=/admin/core/snapshot/")
        page.locator('[name="username"]').fill(admin_user.username)
        page.locator('[name="password"]').fill("testpassword")
        page.get_by_role("button", name="Log in", exact=True).click()
        sidebar = page.locator(".folder-sidebar")
        expect(sidebar).to_be_visible()
        expect(sidebar.get_by_role("link", name="Folders", exact=True)).to_be_visible()
        sidebar.get_by_role("button", name="Expand Research", exact=True).click()
        expect(sidebar.get_by_role("link", name="Web archiving", exact=True)).to_be_visible()

        def choose(label):
            sidebar.get_by_role("button", name="Choose sidebar view").click()
            page.locator("#library-mode-menu").get_by_role("menuitem", name=label, exact=True).click()
            expect(page.locator("#result_list tbody tr")).to_have_count(13)

        def open_anchored_menu(trigger):
            # Sample before the queued toggle handler and again at paint. The
            # browser may render the open popover before delivering that event.
            trigger.evaluate("""button => {
                const menu = button.popoverTargetElement;
                const sample = () => {
                    const box = menu.getBoundingClientRect();
                    return {visible: menu.checkVisibility({visibilityProperty: true}), x: box.x, y: box.y};
                };
                window.menuOpening = new Promise(resolve => menu.addEventListener('toggle', () => {
                    const opening = sample();
                    requestAnimationFrame(() => resolve([opening, sample()]));
                }, {once: true, capture: true}));
            }""")
            trigger.click()
            opening, painted = page.evaluate("window.menuOpening")
            assert painted["visible"]
            if opening["visible"]:
                assert (opening["x"], opening["y"]) == pytest.approx((painted["x"], painted["y"]), abs=1)

        page.screenshot(path=str(evidence / "all-snapshots.png"))
        open_anchored_menu(sidebar.get_by_role("button", name="Choose sidebar view"))
        expect(page.locator("#library-mode-menu")).to_have_css("animation-duration", "0.05s")
        page.screenshot(path=str(evidence / "view-menu.png"))
        page.keyboard.press("Escape")
        sidebar.get_by_role("link", name="Web archiving", exact=True).click()
        expect(page.locator("#result_list tbody tr")).to_have_count(3)
        assert parse_qs(urlsplit(page.url).query)["folder_label"] == ["Web archiving"]
        choose("Tags")
        expect(sidebar.locator(".library-entry")).to_have_count(100)
        sidebar.get_by_role("button", name="Find a tag", exact=True).click()
        sidebar.get_by_role("searchbox", name="Find a tag").fill("python")
        expect(sidebar.locator(".library-entry:visible")).to_have_count(1)
        expect(page.locator("#result_list tbody tr")).to_have_count(13)
        page.keyboard.press("Escape")
        page.screenshot(path=str(evidence / "tags.png"))
        sidebar.get_by_role("link", name="python", exact=True).click()
        expect(page.locator("#result_list tbody tr")).to_have_count(4)
        assert parse_qs(urlsplit(page.url).query)["tag_label"] == ["python"]
        choose("Tags")
        sidebar.get_by_role("link", name="python", exact=True).hover()
        page.emulate_media(reduced_motion="reduce")
        open_anchored_menu(sidebar.get_by_role("button", name="Actions for python", exact=True))
        menu = page.locator(".folder-menu:popover-open")
        expect(menu).to_have_css("animation-name", "none")
        expect(menu.get_by_role("menuitem", name="Rename", exact=True)).to_be_visible()
        expect(menu.get_by_role("menuitem", name="Delete snapshots", exact=True)).to_be_visible()
        assert menu.locator(".library-delete:visible").all_text_contents() == ["Delete tag", "Delete snapshots"]
        tag_delete = menu.get_by_role("menuitem", name="Delete tag", exact=True)
        assert tag_delete.evaluate("(button) => new URL(button.form.action).pathname") == f"/admin/core/tag/{python_tag_id}/delete/"
        assert tag_delete.evaluate("(button) => button.form.method") == "post"
        assert "tag=" in require(menu.get_by_role("menuitem", name="CSV", exact=True).get_attribute("href"))
        page.screenshot(path=str(evidence / "tag-actions.png"))
        menu.get_by_role("menuitem", name="Share", exact=True).click()
        share = page.get_by_role("dialog", name="Share")
        expect(share.locator(".abx-share-heading")).to_have_text("Share: Tag python")
        expect(share.locator(".abx-share-heading use")).to_have_attribute("href", "#library-tag")
        tag_link = share.get_by_label("Share URL").input_value()
        share.get_by_role("button", name="Export", exact=True).click()
        formats = share.get_by_role("menu", name="Export snapshots")
        csv_url = require(formats.get_by_role("menuitem", name="CSV").get_attribute("href"))
        assert parse_qs(urlsplit(csv_url).query)["tag"] == [str(python_tag_id)]
        page.keyboard.press("Escape")
        expect(formats).to_be_hidden()
        trigger = sidebar.get_by_role("button", name="Actions for python", exact=True)
        page.mouse.move(1, 1)
        expect(trigger.locator("..")).to_have_css("opacity", "1")
        anchor = trigger.bounding_box()
        bubble = share.bounding_box()
        caret = share.evaluate("el => parseFloat(getComputedStyle(el,'::before').left)")
        assert anchor is not None
        assert bubble is not None
        assert bubble["x"] + caret == pytest.approx(anchor["x"] + anchor["width"] / 2, abs=2)
        assert bubble["y"] == pytest.approx(anchor["y"] + anchor["height"] + 9, abs=2)
        assert parse_qs(urlsplit(tag_link).query)["tag"] == [str(python_tag_id)]
        assert tag_link == sidebar.get_by_role("link", name="python", exact=True).evaluate("link => link.href")
        expect(share.locator(".share-scope")).to_have_text("Only signed in users can see this view")
        edit_snapshots = share.get_by_role("link", name="Edit individual snapshot permissions")
        expect(edit_snapshots).to_have_attribute("href", tag_link)
        expect(share.get_by_label("Owner", exact=True)).to_be_hidden()
        expect(share.get_by_label("Email address")).to_have_count(0)
        edit_snapshots.click()
        expect(page).to_have_url(tag_link)
        expect(page.locator("#result_list tbody tr")).to_have_count(4)
        page.goto(f"{origin}/admin/core/snapshot/?sidebar=domains")
        expect(sidebar.locator(".library-entry")).to_have_count(9)
        sidebar.get_by_role("button", name="Find a domain", exact=True).click()
        sidebar.get_by_role("searchbox", name="Find a domain").fill("django")
        expect(sidebar.locator(".library-entry:visible")).to_have_count(1)
        page.keyboard.press("Escape")
        page.screenshot(path=str(evidence / "domains.png"))
        sidebar.get_by_role("button", name="Expand djangoproject.com", exact=True).click()
        child = sidebar.get_by_role("link", name="docs.djangoproject.com", exact=True)
        expect(child).to_be_visible()
        expect(child.locator("strong")).to_have_text(["docs.", ""])
        expect(child.locator(".library-domain-icon")).to_have_count(0)
        child.hover()
        sidebar.get_by_role("button", name="Actions for docs.djangoproject.com", exact=True).click()
        child_menu = page.get_by_role("menu", name="docs.djangoproject.com", exact=True)
        expect(child_menu).to_be_visible()
        assert parse_qs(urlsplit(require(child_menu.get_by_role("menuitem", name="CSV", exact=True).get_attribute("href"))).query)[
            "domain"
        ] == [
            "docs.djangoproject.com",
        ]
        page.screenshot(path=str(evidence / "domain-sidebar-children.png"))
        child_menu.get_by_role("menuitem", name="Share", exact=True).click()
        expect(share.locator(".abx-share-heading")).to_have_text("Share: Domain docs.djangoproject.com")
        expect(share.locator(".abx-share-heading circle")).to_have_count(1)
        domain_link = share.get_by_label("Share URL").input_value()
        assert parse_qs(urlsplit(domain_link).query)["domain"] == ["docs.djangoproject.com"]
        page.keyboard.press("Escape")
        sidebar.get_by_role("button", name="Collapse djangoproject.com", exact=True).click()
        expect(child).to_be_hidden()
        sidebar.get_by_role("link", name="djangoproject.com", exact=True).hover()
        sidebar.get_by_role("button", name="Actions for djangoproject.com", exact=True).click()
        menu = page.locator(".folder-menu:popover-open")
        expect(menu.get_by_role("menuitem", name="Rename", exact=True)).to_have_count(0)
        expect(menu.get_by_role("menuitem", name="Merge...", exact=True)).to_have_count(0)
        expect(menu.get_by_role("menuitem", name="Delete tag", exact=True)).to_have_count(0)
        sidebar_exports = menu.locator("[data-export-format]").evaluate_all("links => links.map(link => link.href)")
        page.screenshot(path=str(evidence / "domain-actions.png"))
        menu.get_by_role("menuitem", name="Delete snapshots", exact=True).click()
        expect(page.get_by_role("main", name="Confirm snapshot deletion")).to_be_visible()
        expect(page.get_by_text("Queue exactly 2 selected snapshots for deletion?", exact=False)).to_be_visible()
        page.goto(f"{origin}/admin/core/snapshot/?sidebar=domains&domain=*.djangoproject.com")
        expect(page.locator("#result_list tbody tr")).to_have_count(2)
        choose("Folders")
        expect(sidebar.locator('.folder-row[data-parent-id=""]')).to_have_count(initial_roots + 3)
        expect(sidebar.get_by_role("link", name="Web archiving", exact=True)).to_be_visible()
        expect(sidebar.get_by_role("link", name="Python & Django", exact=True)).to_be_visible()
        public = browser.new_page(viewport={"width": 1440, "height": 1000})
        public_origin = live_server.url.replace("localhost", "web.archivebox.localhost")
        for mode in ("folders", "tags", "domains"):
            public.goto(f"{public_origin}/public/?sidebar={mode}")
            public_sidebar = public.locator(".folder-sidebar")
            expect(public_sidebar).to_be_visible()
            expect(public_sidebar.get_by_text("private-only", exact=True)).to_have_count(0)
            expect(public_sidebar.get_by_text("rfc-editor.org", exact=True)).to_have_count(0)
            expect(public_sidebar.locator(".folder-new,.folder-edit,.library-delete,.library-add,[data-sidebar-tag-merge]")).to_have_count(
                0,
            )
            expect(public_sidebar.locator("[draggable=true]")).to_have_count(0)
            public.screenshot(path=str(evidence / f"public-{mode}.png"))
        public.locator(".folder-sidebar").get_by_role("link", name="djangoproject.com", exact=True).click()
        expect(public.locator("#result_list tbody tr")).to_have_count(2)
        page.goto(f"{origin}/admin/core/snapshot/?sidebar=tags")
        sidebar.get_by_role("button", name="Add tag", exact=True).click()
        new_tag = sidebar.get_by_role("textbox", name="New tag name")
        new_tag.fill("cancelled-tag")
        new_tag.press("Escape")
        expect(new_tag).to_be_hidden()
        sidebar.get_by_role("button", name="Add tag", exact=True).click()
        new_tag.fill("new-sidebar-tag")
        new_tag.press("Enter")
        expect(sidebar.get_by_role("link", name="new-sidebar-tag", exact=True)).to_be_visible()
        expect(new_tag).to_be_hidden()
        expect(page).to_have_url(f"{origin}/admin/core/snapshot/?sidebar=tags")
        page.goto(f"{origin}/admin/core/snapshot/?sidebar=domains")
        sidebar.get_by_role("link", name="Add domain", exact=True).click()
        expect(page).to_have_url(f"{origin}/admin/domains/")
        expect(page.locator("#domains-table[data-url] #result_list")).to_be_visible()
        page.get_by_role("link", name="Newest Snapshot", exact=True).click()
        expect(page).to_have_url(f"{origin}/admin/domains/?o=newest")
        expect(page.locator("#domains-table[data-url] #result_list")).to_be_visible()
        domains_response = browser_loopback_get(page, f"{page.url}&table=1")
        assert domains_response.ok and "/favicon/missing.ico" in domains_response.text
        expect(page.get_by_role("columnheader", name="Actions", exact=True)).to_have_count(0)
        for label in ("Total Size", "Newest Snapshot", "Oldest Snapshot"):
            expect(page.get_by_role("columnheader", name=label, exact=True)).to_be_visible()
        django_row = page.get_by_role("row").filter(has=page.get_by_role("link", name="djangoproject.com", exact=True))
        expect(django_row.locator(".library-domain-icon svg")).to_be_visible()
        expect(django_row.locator(".library-domain-icon img")).to_have_count(0)
        archivebox_row = page.get_by_role("row").filter(has=page.get_by_role("link", name="archivebox.io", exact=True))
        expect(archivebox_row.locator(".library-domain-icon svg")).to_be_visible()
        expect(archivebox_row.locator(".library-domain-icon img")).to_have_count(0)
        persona_badge = archivebox_row.get_by_role("link", name="ArchiveBox Documentation Profile")
        expect(persona_badge).to_be_visible()
        expect(persona_badge).to_have_css("white-space", "nowrap")
        expect(persona_badge).to_have_css("text-overflow", "ellipsis")
        assert persona_badge.evaluate("badge => badge.scrollWidth > badge.clientWidth")
        expect(archivebox_row.get_by_role("link", name="Reference Library")).to_be_hidden()
        more_personas = archivebox_row.get_by_role("button", name="Show all 3 personas")
        expect(more_personas).to_have_text("+1")
        # Check the private domain really is indexed so its absence on the public sidebar is meaningful.
        expect(page.get_by_role("link", name="rfc-editor.org", exact=True)).to_be_visible()
        expect(page.locator("#progress")).to_have_count(0)
        page.screenshot(path=str(evidence / "admin-domains.png"))
        more_personas.click()
        expect(archivebox_row.get_by_role("link", name="Reference Library")).to_be_visible()
        page.screenshot(path=str(evidence / "admin-domain-personas.png"))
        archivebox_row.get_by_role("button", name="Show fewer personas").click()
        expect(archivebox_row.get_by_role("link", name="Reference Library")).to_be_hidden()
        django_row.get_by_role("button", name="Expand djangoproject.com", exact=True).click()
        child_row = page.locator('tr[data-domain="docs.djangoproject.com"]')
        expect(child_row).to_be_visible()
        expect(child_row.locator(".library-domain-icon")).to_have_count(0)
        child_row.get_by_role("checkbox").check()
        with page.expect_download() as child_export:
            page.get_by_role("button", name="Export", exact=True).click()
            export_menu = page.locator("#snapshot-export-menu-list")
            expect(export_menu.locator("small").first).to_be_visible()
            expect(export_menu.locator("small").first).to_have_text("4GB / PART")
            export_menu.get_by_role("menuitem", name="CSV", exact=True).click()
        assert parse_qs(urlsplit(child_export.value.url).query)["domain"] == ["docs.djangoproject.com"]
        child_row.get_by_role("button", name="Actions for docs.djangoproject.com", exact=True).press("ArrowDown")
        child_menu = page.get_by_role("menu", name="docs.djangoproject.com", exact=True)
        expect(child_menu).to_be_visible()
        assert parse_qs(
            urlsplit(require(child_menu.get_by_role("menuitem", name="Delete snapshots", exact=True).get_attribute("href"))).query,
        )["domain"] == ["docs.djangoproject.com"]
        page.screenshot(path=str(evidence / "admin-domain-children.png"))
        page.keyboard.press("Escape")
        django_row.get_by_role("button", name="Collapse djangoproject.com", exact=True).click()
        expect(child_row).to_be_hidden()
        expect(child_row.get_by_role("checkbox", include_hidden=True)).not_to_be_checked()
        django_row.get_by_role("checkbox", name="Select djangoproject.com").check()
        page.set_viewport_size({"width": 640, "height": 900})
        domain_search = page.get_by_role("combobox", name="Search domains", exact=True)
        expect(domain_search).to_be_visible()
        expect(domain_search).to_have_attribute("data-placeholder", "Search domains...")
        controls = [
            page.get_by_role("button", name="Export", exact=True),
            page.locator(".action-rearchive-wrapper"),
            page.locator('button[data-admin-action="delete_selected"]'),
            page.locator(".action-summary"),
        ]
        boxes = [control.bounding_box() for control in controls]
        # A full-width caret can push the icon outside a correctly sized button.
        export_box = require(boxes[0])
        icon = require(controls[0].locator("svg").bounding_box())
        assert icon["width"] > 0 and export_box["x"] < icon["x"] < export_box["x"] + export_box["width"] - icon["width"]
        assert max(require(box)["y"] for box in boxes) < min(require(box)["y"] + require(box)["height"] for box in boxes)
        assert len({require(box)["height"] for box in boxes[:3]}) == 1
        page.screenshot(path=str(evidence / "admin-domain-actions-tablet.png"))
        with page.expect_download() as bulk_export:
            page.get_by_role("button", name="Export", exact=True).click()
            export_menu = page.locator("#snapshot-export-menu-list")
            expect(export_menu.locator("small").first).to_be_visible()
            expect(export_menu.locator("small").first).to_have_text("4GB / PART")
            export_menu.get_by_role("menuitem", name="CSV", exact=True).click()
        assert bulk_export.value.suggested_filename.endswith(".csv")
        assert parse_qs(urlsplit(bulk_export.value.url).query)["domain"] == ["*.djangoproject.com"]
        page.set_viewport_size({"width": 1440, "height": 1000})
        django_row.get_by_role("button", name="Actions for djangoproject.com", exact=True).press("ArrowDown")
        menu = page.get_by_role("menu", name="djangoproject.com")
        expect(menu).to_be_visible()
        assert menu.locator("[data-export-format]").evaluate_all("links => links.map(link => link.href)") == sidebar_exports
        page.screenshot(path=str(evidence / "admin-domain-actions.png"))
        menu.get_by_role("menuitem", name="Delete snapshots", exact=True).click()
        expect(page.get_by_role("main", name="Confirm snapshot deletion")).to_be_visible()
        expect(page.get_by_text("Queue exactly 2 selected snapshots for deletion?", exact=False)).to_be_visible()
        page.goto(f"{origin}/admin/domains/")
        page.get_by_role("checkbox", name="Select djangoproject.com").check()
        page.locator('button[data-admin-action="delete_selected"]').click()
        expect(page.get_by_role("main", name="Confirm snapshot deletion")).to_be_visible()
        expect(page.get_by_text("Queue exactly 2 selected snapshots for deletion?", exact=False)).to_be_visible()
        page.goto(f"{origin}/admin/core/snapshot/?sidebar=tags")
        sidebar.get_by_role("link", name="unused-tag", exact=True).hover()
        sidebar.get_by_role("button", name="Actions for unused-tag", exact=True).click()
        menu = page.locator(".folder-menu:popover-open")
        expect(menu.get_by_role("menuitem", name="Delete tag", exact=True)).to_be_visible()
        expect(menu.get_by_role("menuitem", name="Delete snapshots", exact=True)).to_have_count(0)
        previous_url = page.url
        original_badge = sidebar.get_by_role("link", name="unused-tag", exact=True).locator(".library-tag-label")
        background = original_badge.evaluate("badge => getComputedStyle(badge).backgroundColor")
        original_box = original_badge.bounding_box()
        menu.get_by_role("menuitem", name="Rename", exact=True).click()
        editor = sidebar.locator(".library-tag-rename-field").get_by_role("textbox", name="Tag name")
        expect(editor).to_be_focused()
        expect(editor.locator("..")).to_have_css("background-color", background)
        edit_box = editor.locator("..").bounding_box()
        assert edit_box is not None
        assert original_box is not None
        assert abs(edit_box["x"] - original_box["x"]) <= 1
        assert abs(edit_box["y"] - original_box["y"]) <= 1
        assert abs(edit_box["height"] - original_box["height"]) <= 1
        assert editor.evaluate("input => input.value.slice(input.selectionStart, input.selectionEnd)") == "unused-tag"
        page.screenshot(path=str(evidence / "sidebar-inline-rename.png"))
        editor.fill("cancelled")
        editor.press("Escape")
        toggle = sidebar.get_by_role("button", name="Actions for unused-tag", exact=True)
        expect(toggle).to_be_focused()
        expect(original_badge).to_be_visible()
        toggle.click()
        menu.get_by_role("menuitem", name="Rename", exact=True).click()
        editor.fill("python-notes")
        with page.expect_response(lambda response: "/rename/" in response.url and response.request.method == "POST") as rename:
            editor.press("Enter")
        assert rename.value.ok
        expect(sidebar.get_by_role("link", name="python-notes", exact=True)).to_be_visible()
        assert page.url == previous_url
        sidebar.get_by_role("link", name="python", exact=True).hover()
        sidebar.get_by_role("button", name="Actions for python", exact=True).click()
        merge = menu.get_by_role("menuitem", name="Merge...", exact=True)
        merge.click()
        target = menu.get_by_role("combobox", name="Merge with", exact=True)
        expect(target).to_be_focused()
        expect(merge).to_be_hidden()
        expect(menu.get_by_role("menuitem", name="Rename", exact=True)).to_be_visible()
        page.screenshot(path=str(evidence / "sidebar-inline-merge.png"))
        target.press("Escape")
        expect(merge).to_be_focused()
        merge.click()
        with page.expect_response(lambda response: "/tags/autocomplete/" in response.url) as suggestions:
            target.fill("python-notes")
        assert suggestions.value.ok
        expect(page.locator("#sidebar_tag_merge_datalist option").first).to_have_attribute("value", "python-notes")
        target.press("Enter")
        expect(page.get_by_text('Merged into "python-notes"', exact=False)).to_be_visible()
        page.goto(f"{origin}/admin/core/snapshot/?sidebar=tags")
        expect(sidebar.get_by_role("link", name="Domains", exact=True)).to_have_count(0)
        tree = sidebar.locator(".folder-tree")
        footer = sidebar.locator(".folder-actions")
        expect(footer.get_by_role("button", name="Export")).to_be_in_viewport()
        expect(footer.get_by_role("button", name="Import")).to_be_in_viewport()
        before = footer.bounding_box()
        pane = sidebar.bounding_box()
        assert before is not None and pane is not None
        assert abs((before["y"] + before["height"]) - (pane["y"] + pane["height"])) <= 1
        tree.evaluate("tree => tree.scrollTop = tree.scrollHeight")
        expect(sidebar.get_by_role("link", name="z-scroll-119", exact=True)).to_have_count(1)
        after = footer.bounding_box()
        assert after is not None and abs(after["y"] - before["y"]) <= 1
        assert tree.evaluate("tree => tree.scrollTop") > 0
        page.set_viewport_size({"width": 400, "height": 800})
        list_exports = page.locator(".snapshot-list-exports").get_by_role("button", name="Export")
        expect(footer).to_be_hidden()
        expect(list_exports).to_have_count(0)
        page.locator(".snapshot-mobile-mode").click()
        sidebar.get_by_role("menuitem", name="Tags", exact=True).click()
        expect(footer.get_by_role("button", name="Export")).to_be_in_viewport()
        expect(footer.get_by_role("button", name="Import")).to_be_in_viewport()
        expect(list_exports).to_have_count(0)
        selected_tag_url = f"{origin}/admin/core/snapshot/?sidebar=tags&tag={python_tag_id}"
        page.goto(selected_tag_url)
        expect(footer).to_be_hidden()
        page.locator(".snapshot-mobile-mode").click()
        sidebar.get_by_role("menuitem", name="Tags", exact=True).click()
        expect(page).to_have_url(selected_tag_url)
        expect(footer.get_by_role("button", name="Export")).to_be_in_viewport()
        # A narrow mouse viewport and a wide touch device both need discoverable
        # row actions before any hover, without changing wide mouse behavior.
        for width, touch in ((390, False), (820, False), (1440, True), (1440, False)):
            context = browser.new_context(
                viewport={"width": width, "height": 1000},
                has_touch=touch,
                storage_state=page.context.storage_state(),
            )
            review = context.new_page()
            for mode in ("folders", "tags", "domains"):
                review.goto(f"{origin}/admin/core/snapshot/?sidebar={mode}")
                if width < 768:
                    review.locator(".snapshot-mobile-mode").click()
                    review.locator("#library-mode-menu").get_by_role("menuitem", name=mode.title(), exact=True).click()
                if width >= 768 and review.locator(".folder-sidebar-reopen").is_visible():
                    review.locator(".folder-sidebar-reopen").click()
                if width >= 768 and review.locator("#folder-sidebar .folder-mobile-toggle[aria-expanded=false]").is_visible():
                    review.locator("#folder-sidebar .folder-mobile-toggle").click()
                review.mouse.move(0, 0)
                actions = review.locator("#folder-sidebar .folder-row-actions:visible").first
                expect(actions).to_have_css("opacity", "1" if width <= 1024 or touch else "0")
                if width <= 1024 or touch:
                    expect(actions).to_have_css("pointer-events", "auto")
                    trigger = actions.locator(".folder-menu-toggle")
                    expect(trigger).to_have_css("width", "36px")
                    assert trigger.evaluate("e => e.getBoundingClientRect().top >= e.closest('.folder-tree').getBoundingClientRect().top")
                    trigger.click()
                    expect(review.locator(".folder-menu:popover-open")).to_be_visible()
                    review.keyboard.press("Escape")
            context.close()
        assert errors == []
        browser.close()
    assert Tag.objects.filter(name="new-sidebar-tag").exists()
    assert not Tag.objects.filter(name="cancelled-tag").exists()
    assert not Tag.objects.filter(name="python").exists()
    assert Tag.objects.get(pk=empty.pk).name == "python-notes"
    assert Tag.objects.get(pk=empty.pk).snapshot_set.count() == 4
    assert Snapshot.objects.count() == 13  # Opening confirmation does not delete.
    assert set(Snapshot.objects.values_list("status", flat=True)) == {Snapshot.StatusChoices.QUEUED}


@pytest.mark.django_db
def test_public_pagination_counts_only_visible_sidebar_matches(client, sidebar_data):
    from lxml.html import fromstring

    _, tag, folder = sidebar_data
    for params, total in [({"folder": folder.pk}, 4), ({"tag": tag.pk}, 3), ({"domain": "*.google.co.uk"}, 3)]:
        first = client.get("/public/", params, HTTP_HOST=WEB_TEST_HOST)
        assert fromstring(first.content).xpath("//*[@data-pagination-pending]")
        response = client.get("/public/", params, HTTP_HOST=WEB_TEST_HOST, HTTP_X_ARCHIVEBOX_SEARCH_FRAGMENT="pagination")
        assert response.status_code == 200
        footer = fromstring(response.content)
        assert footer.get("class") == "public-pagination"
        assert f"{total} snapshots" in " ".join(footer.text_content().split())
        assert "Page 1 of 2" in footer.text_content()
        assert footer.xpath('.//a[@aria-label="Page 2" and contains(@href, "page=2")]')
