# ci-workers: 1
# Each view runs a real server, Chromium and SQLite indexer. Running
# them together can starve the server while the browser waits for progress.
"""Exercise the actual mobile editor, including remounts after a streamed search."""

from archivebox.tests.conftest import set_machine_config
from archivebox.tests import user_manager, require
import re
from urllib.parse import urlsplit

import pytest


@pytest.mark.django_db(transaction=True)
def test_operator_editor_on_phone(live_server, admin_user, crawl, browser_runtime):
    from playwright.sync_api import expect, sync_playwright

    from archivebox.core.models import Folder, Snapshot, Tag

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}", SEARCH_BACKEND_WORD2VEC_ENABLED=True)
    tagged = Snapshot.objects.create(url="https://example.org/one", title="Tagged page", crawl=crawl)
    tagged.tags.add(Tag.objects.create(name="ABC:DEF", created_by=admin_user))
    research = Folder.objects.create(name="Research")
    Folder.objects.create(name="Field notes", parent=research, rules={"query": "title:Tagged"})
    Snapshot.objects.create(url="https://example.org/two", title="Other page", crawl=crawl)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 320, "height": 640}, is_mobile=True, has_touch=True)
        page.goto(f"http://admin.archivebox.localhost:{port}/admin/login/?next=/admin/core/snapshot/")
        page.locator('[name="username"]').fill(admin_user.username)
        page.locator('[name="password"]').fill("testpassword")
        page.get_by_role("button", name="Log in", exact=True).click()
        field = page.get_by_role("combobox", name="Search snapshots")
        hidden = page.locator("#changelist-search [name=q]")

        field.tap()
        options = page.locator("#changelist-search [role=option]")
        examples = options.last
        expect(examples.locator(".suggestion-name")).to_have_text("Django SQL Operators:")
        expect(examples).to_contain_text("failed_plugins__gt:5")
        expect(examples).to_contain_text("tags:research")
        assert examples.evaluate("row => row.scrollWidth <= row.clientWidth")
        field.press("ArrowUp")
        expect(examples).to_have_attribute("aria-selected", "true")
        field.press("Enter")
        expect(options.locator(".suggestion-name")).to_have_text(
            [
                "failed_plugins__gt:5",
                "tags:research",
                "created_at__past_days:7",
                "output_size__gte:50MB",
                'title:"space station"',
                "domain:nasa.gov,esa.int",
                "url:/press-release/",
                "tags:astronomy,infrared",
                "filetype:pdf,png",
                "bookmarked:2026-03",
                "domain:^docs.",
                "tags:^python$,^django$",
            ],
        )
        field.press("Tab")
        expect(hidden).to_have_value("failed_plugins__gt:5 ")

        def expect_icon_painted(icon):
            # Newly inserted SVG uses resolve on a render frame even when the
            # sprite is already in the browser's HTTP cache.
            page.wait_for_function("use => use.getBBox().width > 0", arg=icon.element_handle())

        expect(field.locator(".filter-badge")).to_have_text("failed_plugins__gt:5")
        expect_icon_painted(field.locator(".badge-icon use"))

        field.fill("url")
        expect(options.locator(".suggestion-name")).to_have_text(["url:", "url_count__gt:1"])
        options.last.tap()
        expect(hidden).to_have_value("url_count__gt:1 ")
        expect(field.locator(".filter-badge")).to_have_text("url_count__gt:1")
        field.fill("url_count__")
        expect(options.locator(".suggestion-name")).to_have_text([f"url_count__{op}:" for op in ("exact", "gt", "gte", "lt", "lte")])

        field.fill("output_size__")
        lookups = ["exact", "not_exact", "gt", "gte", "lt", "lte", "in", "not_in", "isnull", "present"]
        expect(options.locator(".suggestion-name")).to_have_text([f"output_size__{op}:" for op in lookups])
        field.fill("~tags__name__ist")
        expect(options.locator(".suggestion-name")).to_have_text(["tags__name__istartswith:"])
        field.press("Tab")
        expect(hidden).to_have_value("~tags__name__istartswith:")

        names = options.locator(".suggestion-name")
        field.fill("archiveresult__yt")
        expect(names).to_have_text(["archiveresult__ytdlp__"])
        field.press("Tab")
        page.keyboard.type("output_size__")
        expect(names).to_have_text([f"archiveresult__ytdlp__output_size__{op}:" for op in lookups])
        page.keyboard.type("gt")
        expect(names).to_have_count(2)
        field.press("Tab")
        page.keyboard.type("10MB ")
        expect(field.locator(".django-filter")).to_have_text("archiveresult__ytdlp__output_size__gt:10MB")
        expect(hidden).to_have_value("archiveresult__ytdlp__output_size__gt:10MB ")
        for path, op in (
            ("ytdlp__succeeded__output_str", "icontains"),
            ("ytdlp__output_files", "has_key"),
            ("chrome__on_snapshot__30_chrome_navigate__failed__output_json__status", "iregex"),
            ("wget__process__stderr", "regex"),
        ):
            field.fill(f"archiveresult__{path}__{op}")
            expect(names).to_have_text([f"archiveresult__{path}__{op}:"])
            assert options.first.evaluate("row => row.scrollWidth <= row.clientWidth")

        query = "(output_size__gt:60MB OR (plugins:podcast_archiver AND output_size__gt:50MB))"
        field.fill(query)
        field.press("Escape")
        field.press("Tab")
        expect(hidden).to_have_value(query)
        badges = field.locator(".filter-badge:has(.badge-icon)")
        expect(badges).to_have_text(["output_size__gt:60MB", "plugins:podcast_archiver", "output_size__gt:50MB"])
        colors = badges.evaluate_all("badges => badges.map(badge => getComputedStyle(badge).backgroundColor)")
        assert colors[0] == colors[2] != colors[1]

        # Keep a long domain filter in a single
        # fixed-height row. The entire query must remain editable on phones.
        domains = "domain:*.x.com,*.twitter.com,*.news.ycombinator.com,*.reddit.com OR plugins:forumdl"
        field.fill(domains)
        field.press("Escape")
        field.press("Tab")
        expect(hidden).to_have_value(domains)
        assert field.evaluate("e => e.scrollHeight <= e.clientHeight && e.scrollWidth > e.clientWidth")

        field.fill('similar:"radio shows" ')
        field.press("Escape")
        field.press("Tab")
        expect(badges).to_have_text('similar:"radio shows"')
        expect(badges.locator("[data-icon]")).to_have_attribute("data-icon", "≈")
        expect(hidden).to_have_value('similar:"radio shows" ')

        field.fill('"ABC:DEF" tag:"ABC:DEF" ')
        field.press("Escape")
        field.press("Tab")
        expect(hidden).to_have_value('"ABC:DEF" tag:"ABC:DEF" ')
        expect(field.locator(".exact")).to_have_text('"ABC:DEF"')
        expect(field.locator(".exact .badge-icon")).to_have_count(0)
        expect(field.locator(".filter-badge:has(.badge-icon)")).to_have_text('tag:"ABC:DEF"')
        expect(field.locator(".badge-icon")).to_have_count(1)

        # Walk across the space back into a badged tag. Delete exactly one
        # character and undo it without disturbing the neighboring term.
        field.fill("tags:sun x")
        field.press("End")
        for key in ("ArrowLeft", "ArrowLeft", "ArrowLeft", "ArrowRight", "Backspace"):
            field.press(key)
        expect(hidden).to_have_value("tags:su x")
        field.press("Control+z")
        expect(hidden).to_have_value("tags:sun x")

        field.fill("ur")
        url_option = page.get_by_role("option", name="url:", exact=False)
        expect(url_option).to_be_visible()
        expect(options.filter(has_text="Django SQL Operators:")).to_have_count(0)
        expect_icon_painted(url_option.locator("svg use"))
        field.press("Tab")
        expect(hidden).to_have_value("url:")
        field.fill("url:example.org ")
        field.press("Escape")
        field.press("Tab")
        expect_icon_painted(field.locator(".badge-icon use"))
        field.fill("fol")
        folder_option = page.get_by_role("option", name="folder:", exact=False)
        expect(folder_option).to_be_visible()
        expect_icon_painted(folder_option.locator("svg use"))
        field.fill('folder:"Research" ')
        field.press("Escape")
        field.press("Tab")
        expect_icon_painted(field.locator(".badge-icon use"))

        field.fill("tag")
        expect(page.locator('[role="option"] .suggestion-name')).to_have_text(["tags:"])
        field.press("Tab")
        expect(hidden).to_have_value("tags:")
        suggestion_prefixes = []

        def record_suggestion_request(request):
            from urllib.parse import parse_qs

            params = parse_qs(urlsplit(request.url).query)
            if params.get("operator") == ["tags"] and "prefix" in params:
                suggestion_prefixes.extend(params["prefix"])

        page.on("request", record_suggestion_request)
        # Observe the handler after ArchiveBox has seen the native input event.
        # Decoration must never detach the text node the browser just edited.
        field.evaluate("""el => {
            window.keptTypingNode = [];
            let node;
            el.addEventListener('input', () => { node = getSelection().focusNode; }, true);
            el.addEventListener('input', () => window.keptTypingNode.push(node.isConnected));
        }""")
        field.press_sequentially("ABC")
        assert page.evaluate("window.keptTypingNode") == [True, True, True]
        page.get_by_role("option", name="ABC:DEF", exact=True).tap()
        expect(hidden).to_have_value('tags:"ABC:DEF" ')
        assert suggestion_prefixes == ["ABC"]

        # The admin stream replaces the form. Count viewport listeners through
        # Chromium's debugger to detect a retained editor after each render.
        cdp = page.context.new_cdp_session(page)

        def viewport_listener_count():
            return cdp.send(
                "Runtime.evaluate",
                {
                    "expression": "(getEventListeners(visualViewport).resize || []).length",
                    "includeCommandLineAPI": True,
                },
            )["result"]["value"]

        # Catalog completion works before the first successful capture by this
        # plugin. Typing a prefix must not invent a plugin of that name.
        saved_query = hidden.input_value()
        field.fill("plugins:paper")
        expect(page.locator('[role="option"] .suggestion-name')).to_have_text(["papersdl"])
        field.fill("folder:Field")
        page.get_by_role("option", name="Research / Field notes").tap()
        expect(hidden).to_have_value('folder:"Research / Field notes" ')
        field.fill(saved_query)
        field.press("Escape")
        before = viewport_listener_count()
        original = field.element_handle()
        field.press("Enter")
        expect(page.locator("#result_list input.action-select")).to_have_count(1)
        expect(page.get_by_role("link", name="Tagged page", exact=True)).to_be_visible()
        page.wait_for_function("original => !original.isConnected", arg=original)
        expect(field).to_be_visible()
        assert viewport_listener_count() == before
        browser.close()


@pytest.mark.django_db(transaction=True)
def test_standalone_mobile_search_submits_from_keyboard(live_server, crawl, browser_runtime):
    from playwright.sync_api import expect, sync_playwright

    from archivebox.core.models import Snapshot
    from archivebox.machine.models import Machine

    port = urlsplit(live_server.url).port
    machine = Machine.current()
    assert machine.config is not None
    machine.config.update(BASE_URL=f"http://archivebox.localhost:{port}", PUBLIC_INDEX=True)
    machine.save(update_fields=["config"])
    Snapshot.objects.create(crawl=crawl, url="https://example.org", title="Mobile keyboard", config={"PERMISSIONS": "public"})

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        url = f"http://web.archivebox.localhost:{port}/public/search-field/"
        desktop = browser.new_page()
        desktop.goto(url)
        assert "archiveresult" not in require(desktop.locator(".django-search-query-input").get_attribute("data-lookups"))
        expect(desktop.get_by_role("button", name="Search", exact=True)).to_be_visible()
        assert desktop.evaluate("typeof window.archiveBoxFocusSearch") == "undefined"
        field = desktop.get_by_role("combobox", name="Search snapshots")
        field.click()
        examples = desktop.get_by_role("option", name=re.compile("Django SQL Operators:"))
        expect(examples).not_to_contain_text("^")
        examples.click()
        advanced = desktop.get_by_role("option", name="domain:^docs.", exact=True)
        expect(advanced).not_to_be_in_viewport()
        field.press("ArrowUp")
        expect(advanced).to_be_in_viewport()
        field.press("Enter")
        expect(desktop.locator("input[name=q]")).to_have_value("tags:^python$,^django$ ")
        for width in (320, 430, 844):
            phone = browser.new_page(
                viewport={"width": width, "height": 400},
                is_mobile=True,
                has_touch=True,
                color_scheme="dark",
                user_agent="ArchiveBoxNative/Android",
            )
            phone.goto(url)
            expect(phone.locator('button[type="submit"]')).to_be_hidden()
            editor = phone.get_by_role("combobox", name="Search snapshots")
            expect(editor).to_have_attribute("enterkeyhint", "search")
            expect(editor).not_to_be_focused()
            assert phone.evaluate("window.archiveBoxFocusSearch()") is True
            expect(editor).to_be_focused()
            examples = phone.get_by_role("option", name=re.compile("Django SQL Operators:"))
            expect(examples).to_be_visible()
            expect(examples).not_to_contain_text("failed_plugins")
            expect(examples).to_contain_text("tags:research")
            examples.tap()
            phone.get_by_role("option", name="created_at__past_days:7", exact=True).tap()
            expect(phone.locator("input[name=q]")).to_have_value("created_at__past_days:7 ")
            expect(editor.locator(".filter-badge")).to_have_text("created_at__past_days:7")
            control = phone.locator(".django-query-control")
            expect(control).to_have_css("background-color", "rgb(30, 30, 30)")
            phone.emulate_media(color_scheme="light")
            expect(control).to_have_css("background-color", "rgb(255, 255, 255)")
            editor.fill('title:"Mobile keyboard"')
            editor.press("Enter")
            expect(phone.get_by_role("link", name="Mobile keyboard", exact=True)).to_be_visible()
            phone.close()
        browser.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("query", "sql_page"),
    [("after:2026", True), ("after:2026 AND sortable", False), ("url:example.org AND after:2026", False)],
)
def test_sort_search_results_by_column(live_server, admin_user, crawl, browser_runtime, query, sql_page):
    from datetime import datetime, timezone

    from playwright.sync_api import expect, sync_playwright

    from archivebox.core.models import Snapshot

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    for title, year in (("Sortable Zebra", 2027), ("Sortable Alpha", 2026), ("Sortable Earlier", 2025)):
        snapshot = Snapshot.objects.create(crawl=crawl, url=f"https://example.org/{year}", title=title)
        Snapshot.objects.filter(pk=snapshot.pk).update(bookmarked_at=datetime(year, 6, 1, tzinfo=timezone.utc))

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page()
        page.goto(f"http://admin.archivebox.localhost:{port}/admin/login/?next=/admin/core/snapshot/")
        page.locator("[name=username]").fill(admin_user.username)
        page.locator("[name=password]").fill("testpassword")
        page.get_by_role("button", name="Log in", exact=True).click()
        field = page.get_by_role("combobox", name="Search snapshots")
        field.fill(query)
        with page.expect_response(lambda response: "/search-stream/" in response.url) as stream:
            field.press("Enter")
        assert stream.value.status == 200
        assert bool(stream.value.header_value("X-ArchiveBox-Search-Page")) is sql_page
        titles = page.locator("#result_list td.field-title_str .status-fetched")
        expect(page.locator("#changelist-search")).not_to_have_attribute("aria-busy", "true")
        expect(titles).to_have_count(2)
        search_requests_after_sort = []
        page.on("request", lambda request: search_requests_after_sort.append(request.url) if "/search-stream/" in request.url else None)
        column = page.locator("#result_list th.column-title_str .text a")
        column.click()
        expect(titles).to_have_text(["Sortable Alpha", "Sortable Zebra"])
        column.click()
        expect(titles).to_have_text(["Sortable Zebra", "Sortable Alpha"])
        assert not search_requests_after_sort
        browser.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("surface", ["public", "admin"])
def test_search_toolbar_aligns_with_sidebar(live_server, admin_user, browser_runtime, surface):
    from playwright.sync_api import sync_playwright
    from archivebox.machine.models import Machine

    port = urlsplit(live_server.url).port
    machine = Machine.current()
    assert machine.config is not None
    machine.config.update(BASE_URL=f"http://archivebox.localhost:{port}", PUBLIC_INDEX=True)
    machine.save(update_fields=["config"])
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 1280, "height": 830})
        if surface == "admin":
            page.goto(f"http://admin.archivebox.localhost:{port}/admin/login/?next=/admin/core/snapshot/%3Fsidebar%3Dfolders")
            page.locator("[name=username]").fill(admin_user.username)
            page.locator("[name=password]").fill("testpassword")
            page.get_by_role("button", name="Log in", exact=True).click()
        else:
            page.goto(f"http://web.archivebox.localhost:{port}/public/?sidebar=folders")

        editor = page.locator("#changelist-search [role=combobox]")
        long_query = " OR ".join(["(tags:research AND title:reports)"] * 8)
        for width, query, wrapped in (
            (1280, 'tags:solar title:"Solar Panel"', False),
            (1100, long_query, True),
            (1100, "tags:solar", False),
            (834, long_query, True),
            (834, "tags:solar", False),
        ):
            page.set_viewport_size({"width": width, "height": 830})
            editor.fill(query)
            editor.press("Escape")
            page.wait_for_function(
                """([wrapped, stacked]) => {
                    const bar = document.querySelector('#changelist #toolbar');
                    const field = bar.querySelector('.django-search-query-input');
                    const editor = field.querySelector('.django-query-control');
                    if (Math.abs(editor.offsetWidth - field.clientWidth) > 1) return false;
                    const library = bar.closest('.snapshot-library');
                    const standard = parseFloat(getComputedStyle(library).getPropertyValue('--library-toolbar-height'));
                    const sidebar = library.querySelector('.folder-sidebar');
                    const header = sidebar.querySelector('.folder-section-heading').getBoundingClientRect();
                    const row = bar.getBoundingClientRect();
                    // At tablet widths both lists place the folder bar directly above search.
                    const aligned = stacked
                        ? Math.abs(sidebar.getBoundingClientRect().bottom - row.top) < 1 && Math.abs(header.height - standard) < 1
                        : Math.abs(row.top - header.top) < 1 && Math.abs(row.bottom - header.bottom) < 1;
                    return aligned && (wrapped ? row.height > standard : Math.abs(row.height - standard) < 1);
                }""",
                arg=[wrapped, width <= 1024],
            )
        browser.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("surface", ["public", "admin"])
def test_editor_searches_only_within_active_view(live_server, admin_user, crawl, browser_runtime, surface):
    from urllib.parse import parse_qs, urlencode
    from playwright.sync_api import expect, sync_playwright

    from archivebox.core.models import Folder, Snapshot
    from archivebox.machine.models import Machine

    port = urlsplit(live_server.url).port
    machine = Machine.current()
    assert machine.config is not None
    machine.config.update(BASE_URL=f"http://archivebox.localhost:{port}", PUBLIC_INDEX=True)
    machine.save(update_fields=["config"])
    folder = Folder.objects.create(name="Field notes", created_by=admin_user)
    # Each near miss differs on exactly one facet. This catches any one filter
    # being dropped even when all the other filters survive a form replacement.
    for name in ("Match", "Other result", "Wrong folder", "Wrong tag", "Wrong domain", "Wrong status", "Private"):
        host = "www.freebsd.org" if name == "Wrong domain" else "news.ycombinator.com"
        snapshot = Snapshot.objects.create(
            crawl=crawl,
            url=f"https://{host}/{name.replace(' ', '-')}",
            title=name,
            folder=None if name == "Wrong folder" else folder,
            status="queued" if name == "Wrong status" else "sealed",
            config={"PERMISSIONS": "private" if name == "Private" else "public"},
        )
        snapshot.save_tags(["other" if name == "Wrong tag" else "notes"])
    tag_id = Snapshot.objects.get(title="Match").tags.get().pk
    params = {"folder": str(folder.pk), "tag": str(tag_id), "domain": "news.ycombinator.com"}
    if surface == "admin":
        params.update(snapshot_status="sealed", permissions="public")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page()
        if surface == "admin":
            base = f"http://admin.archivebox.localhost:{port}/admin/core/snapshot/"
            page.goto(f"http://admin.archivebox.localhost:{port}/admin/login/")
            page.locator("[name=username]").fill(admin_user.username)
            page.locator("[name=password]").fill("testpassword")
            page.get_by_role("button", name="Log in", exact=True).click()
        else:
            base = f"http://web.archivebox.localhost:{port}/public/"
        page.goto(base + "?" + urlencode(params))
        editor = page.locator("#changelist-search [role=combobox]")
        rows = page.locator("#result_list tbody tr")
        expected = ["Match", "Other result"] + (["Wrong status"] if surface == "public" else [])
        expect(rows).to_have_count(len(expected))
        editor.fill("title:")
        expect(page.locator("#changelist-search [role=option] .suggestion-name")).to_have_text(expected)
        # Let typing start the real stream. Results must leave the caret in
        # place so the next keystroke continues the same expression.
        streams = []
        page.on("request", lambda req: streams.append(parse_qs(urlsplit(req.url).query)["q"][0]) if "/search-stream/" in req.url else None)
        # Keep typing across a tick. A trailing debounce would still have
        # made no request when the last character is entered.
        editor.press("End")
        page.keyboard.type("Match", delay=420)
        assert len(streams) == 1
        assert "title:Match".startswith(streams[0]) and streams[0] != "title:Match"
        with page.expect_request("**/search-stream/?*", timeout=5000):
            editor.press("Escape")
        expect(rows).to_have_count(1)
        expect(rows.first).to_contain_text("Match")
        expect(editor).to_be_focused()
        assert streams[1:] == ["title:Match"]
        # Hold the next real HTTP response in Chrome so Enter must cancel
        # the in-flight automatic stream, even for an identical query.
        network = page.context.new_cdp_session(page)
        network.send("Network.enable")
        network.send(
            "Network.emulateNetworkConditions",
            {"offline": False, "latency": 1000, "downloadThroughput": -1, "uploadThroughput": -1},
        )
        query = "title:Match OR title:Wrong OR title:Private"
        with page.expect_request("**/search-stream/?*", timeout=5000) as automatic:
            page.keyboard.type(" OR title:Wrong OR title:Private")
            editor.press("Escape")
        assert streams[1:] == ["title:Match", query]
        with page.expect_event("requestfailed", predicate=lambda req: req == automatic.value, timeout=5000):
            editor.press("Enter")
        assert "ABORTED" in require(automatic.value.failure)
        network.detach()
        expect(rows).to_have_count(len(expected) - 1)
        expect(rows.filter(has_text="Match")).to_have_count(1)
        assert streams[1:] == ["title:Match", query, query]
        # Enter on an empty editor uses a normal GET, unlike the streamed search.
        # It must restore the complete scoped list and all its active filter keys.
        page.get_by_role("button", name="Clear search", exact=True).click()
        editor.press("Escape")
        editor.press("Enter")
        expect(rows).to_have_count(len(expected))
        assert {k: v for k, v in parse_qs(urlsplit(page.url).query).items() if k in params} == {k: [v] for k, v in params.items()}
        if surface == "public":
            # A missing outlink artifact cannot keep the stream busy after all
            # candidates have been visited.
            page.set_viewport_size({"width": 320, "height": 640})
            long_query = " OR ".join(["(title:Match AND ~title:Wrong)"] * 7 + ["linksto:missing.example"])
            editor.fill(long_query)
            editor.press("Escape")
            editor.press("Enter")
            expect(rows).to_have_count(1)
            expect(page.locator(".public-snapshot-toolbar")).not_to_have_attribute("aria-busy", "true")
            expect(page.get_by_text("Showing confirmed matches", exact=False)).to_have_count(0)
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            # Both lists use the one-line phone editor. Overflow scrolls
            # inside the focused query without widening the document.
            expect(editor).to_be_focused()
            assert editor.evaluate("el => el.scrollWidth > el.clientWidth && el.scrollHeight <= el.clientHeight")
        browser.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("view", ["public", "list", "grid"])
def test_progress_stays_visible_until_late_file_hit(archivebox_daemon_server, browser_runtime, view):
    import json
    import shutil
    from uuid import UUID

    from playwright.sync_api import expect, sync_playwright
    from archivebox.tests.test_snapshot_output_stacks import IMAGE_FIXTURE
    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.tests.test_orm_helpers import use_archivebox_db
    from archivebox.crawls.models import Crawl
    from archivebox.plugins.output_groups import display_plugin_name

    server = archivebox_daemon_server(SEARCH_BACKEND_ENGINE="sqlite", PUBLIC_INDEX="true", BASE_URL="http://archivebox.localhost")
    server.wait_for_workers(("worker_uvicorn",))
    port = server.port
    with use_archivebox_db(server.data_dir):
        owner = user_manager().create_superuser(username="stream-reader", password="testpassword")
        crawl = Crawl.objects.create(urls="https://www.jonashietala.se", created_by=owner, status="sealed", retry_at=None)
        snap = None
        for i in range(15):
            snap = Snapshot.objects.create(
                id=UUID(int=i + 1),
                crawl=crawl,
                status="sealed",
                retry_at=None,
                url=f"https://www.jonashietala.se/{i}",
                title="Early metadata" if i == 0 else "Late content" if i == 14 else f"Unmatched {i}",
                config={"PERMISSIONS": "public"},
            )
            if i == 0:
                image = snap.output_dir / "screenshot" / "screenshot.png"
                image.parent.mkdir(parents=True)
                shutil.copyfile(IMAGE_FIXTURE, image)
                ArchiveResult.objects.create(
                    snapshot=snap,
                    plugin="screenshot",
                    status="succeeded",
                    output_str="screenshot.png",
                    output_files={"screenshot.png": {"size": image.stat().st_size, "mimetype": "image/png"}},
                )
        # Use the real SQLite indexer. A literal near the end of this indexed
        # article arrives in a later read window, after the first SQL result.
        from archivebox.tests.test_search import index_text

        assert snap is not None
        index_text(snap, "details " * 650_000 + " sunrise", server.data_dir)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page()
        if view == "public":
            page.goto(f"http://web.archivebox.localhost:{port}/public/")
            row_selector = "#result_list tbody tr[data-snapshot-id]"
        else:
            origin = f"http://admin.archivebox.localhost:{port}"
            path = "/admin/core/snapshot/grid/" if view == "grid" else "/admin/core/snapshot/"
            page.goto(f"{origin}/admin/login/?next={path}")
            page.locator("#id_username").fill(owner.username)
            page.locator("#id_password").fill("testpassword")
            page.get_by_role("button", name="Log in", exact=True).click()
            page.wait_for_url(origin + path)
            row_selector = ".cards > .card" if view == "grid" else "#result_list tbody tr[data-snapshot-id]"
        rows = page.locator(row_selector)
        editor = page.locator("#changelist-search [role=combobox]")
        original_editor = editor.element_handle()
        editor.fill('title:Early OR "sunrise"')
        editor.press("Escape")
        # Capture the state in the submit event itself, before a fast response
        # can replace stale collection totals and mask this regression.
        page.evaluate(
            """rowSelector => {
                document.addEventListener('submit', () => {
                    window.pendingSearchFooter = [...document.querySelectorAll(
                        '.public-pagination, #changelist .paginator, #changelist .action-total-count'
                    )].map(node => node.textContent.trim()).join('');
                }, {once: true});
                // Read the deadline and label in the same browser turn. The
                // final fragment can replace this state between Playwright calls.
                const observer = new MutationObserver(() => {
                    const earlyRows = document.querySelectorAll(rowSelector);
                    if (earlyRows.length !== 1 || !earlyRows[0].textContent.includes('Early metadata')) return;
                    const bar = document.querySelector('.archivebox-search-stream-status progress');
                    const status = bar?.closest('.archivebox-search-stream-status');
                    if (!status || bar.max !== 30 || !bar.hasAttribute('value')) return;
                    if (!bar.checkVisibility({visibilityProperty: true}) || !bar.offsetWidth || !bar.offsetHeight) return;
                    window.lateFileProgress = [status.textContent, Math.floor(bar.value)];
                    observer.disconnect();
                });
                observer.observe(document.body, {subtree: true, childList: true, characterData: true});
            }""",
            row_selector,
        )
        # Visibility can precede the lazy iframe's first navigation. Count
        # from submission so an early reload is caught too, regardless of when
        # Playwright sees the first streamed row.
        requests = []
        if view == "public":
            page.on("request", lambda request: requests.append(request.url))
        with page.expect_response(lambda response: "/search-stream/" in response.url) as stream:
            editor.press("Enter")
        assert stream.value.ok, f"Search stream returned HTTP {stream.value.status}"
        assert page.evaluate("window.pendingSearchFooter") == ""
        expect(rows).to_have_count(1)
        first = rows.filter(has_text="Early metadata")
        # Admin lists load a saved screenshot directly; the public list keeps
        # the plugin card iframe. Preserve each surface's actual preview state
        # while late search results append, rather than requiring an iframe.
        preview = first.locator("iframe" if view == "public" else "img.screenshot-thumbnail")
        expect(preview).to_be_visible()
        if view != "public":
            assert preview.evaluate("image => image.complete && image.naturalWidth > 0")
        # Observe the live result container itself. A same-looking replacement
        # would discard focus, text selection and native preview state.
        first_row = first.element_handle()
        removals = first_row.evaluate_handle("""row => {
            const removed = [];
            new MutationObserver(records => {
                for (const record of records) removed.push(...record.removedNodes);
            }).observe(row.parentElement, {childList: true});
            return removed;
        }""")
        original = preview.element_handle()
        browsing_context = None
        image_state = None
        if view == "public":
            browsing_context = original.evaluate_handle("el => el.contentWindow")
        else:
            image_state = original.evaluate("image => [image.currentSrc, image.naturalWidth, image.naturalHeight]")
            # The admin image is already complete and can come from cache.
            page.on("request", lambda request: requests.append(request.url))
        target = preview.get_attribute("src")
        progress_text = page.wait_for_function("window.lateFileProgress", timeout=5000).json_value()
        provider = display_plugin_name("search_backend_sqlite").removesuffix(" Search")
        assert progress_text[0] == f"Searching {provider} {progress_text[1]}s/30s idle"
        expect(rows.filter(has_text="Late content")).to_be_visible(timeout=30000)
        # Keep verification counts on the wire, separate from the toolbar's deadline.
        work = (json.loads(line[5:]) for line in stream.value.text().splitlines() if line.startswith("work "))
        assert any(sample.get("checked") == 13 and sample.get("total") == 14 for sample in work)
        expect(page.locator(".archivebox-search-stream-status:visible")).to_have_count(0)
        expect(rows).to_have_count(2)
        assert original.evaluate("el => el.isConnected")
        if view == "public":
            assert browsing_context is not None
            assert original.evaluate("(el, previous) => el.contentWindow === previous", browsing_context)
        else:
            assert image_state is not None
            assert original.evaluate("image => [image.currentSrc, image.naturalWidth, image.naturalHeight]") == image_state
            assert original.evaluate("image => image.complete")
        assert first_row.evaluate("row => row.isConnected && row === row.parentElement.firstElementChild")
        assert removals.evaluate("removed => removed.length") == 0
        preview_requests = [url for url in requests if url.endswith(target)]
        assert len(preview_requests) == (1 if view == "public" else 0), preview_requests
        parts = [
            (kind, json.loads(payload))
            for line in stream.value.text().splitlines()
            for kind, _, payload in (line.partition(" "),)
            if kind in {"first", "rows"}
        ]
        assert parts[0][0] == "first"
        assert parts[0][1]["count"] == 1
        assert parts[-1][0] == "rows"
        assert parts[-1][1]["count"] == 2
        assert parts[-1][1]["done"] is True
        bodies = [part["html"] for _, part in parts]
        for row in rows.all():
            row_id = row.get_attribute("data-snapshot-id")
            assert sum(f'data-snapshot-id="{row_id}"' in body for body in bodies) == 1

        assert len(bodies) >= 2
        assert all("changelist-search" not in body and "folder-sidebar" not in body for body in bodies[1:])
        if view == "public":
            assert original_editor.evaluate("el => el.isConnected")
        if view == "grid":
            late = rows.filter(has_text="Late content")
            expect(late).to_have_attribute("draggable", "true")
            late.get_by_role("checkbox").check()
            expect(late).to_have_class(re.compile("selected-card"))
        browser.close()
