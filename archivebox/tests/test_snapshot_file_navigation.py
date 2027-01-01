"""File browsing keeps the snapshot URL and browser history in sync."""

from archivebox.tests.conftest import set_machine_config
from archivebox.tests import require
import zipfile
from urllib.parse import quote, urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("surface", ["snapshot", "web", "same-origin"])
@pytest.mark.parametrize("viewport", [(1280, 720), (390, 844), (844, 390)])
def test_snapshot_file_navigation(snapshot, live_server, browser_runtime, surface, viewport, tmp_path):
    from archivebox.core.routes_util import get_snapshot_host

    port = urlsplit(live_server.url).port
    config = {"BASE_URL": f"http://archivebox.localhost:{port}"}
    if surface == "same-origin":
        config["SERVER_SECURITY_MODE"] = "unsafe-onedomain-noadmin"
    set_machine_config(**config)
    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    root = snapshot.output_dir / "ytdlp"
    nested = root / "Nested %3A & café"
    nested.mkdir(parents=True)
    (nested / "note.txt").write_text("saved folder content")
    for index in range(40):
        (snapshot.output_dir / f"folder{index:02}").mkdir()
    host = get_snapshot_host(str(snapshot.id)).split(":")[0]
    shell = (
        f"http://{host}:{port}/index.html"
        if surface == "snapshot"
        else f"http://web.archivebox.localhost:{port}{snapshot.get_absolute_url()}/index.html"
    )
    if surface == "same-origin":
        shell = f"http://archivebox.localhost:{port}{snapshot.get_absolute_url()}/index.html"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=[*browser_runtime["chrome_args"], "--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
        )
        page = browser.new_page(accept_downloads=True, viewport={"width": viewport[0], "height": viewport[1]})
        page.goto(f"{shell}#?files=1")
        shell = page.url.split("#")[0]
        files = page.frame_locator("#main-frame")
        files.get_by_role("link", name="ytdlp/", exact=True).click()
        expect(page).to_have_url(f"{shell}#ytdlp/?files=1")
        expect(files.get_by_role("heading", name="ytdlp/", level=1, exact=True)).to_be_visible()
        files.get_by_role("link", name=f"{nested.name}/", exact=True).click()
        expect(page).to_have_url(f"{shell}#ytdlp/{quote(nested.name)}/?files=1")
        nested_url = page.url
        assert "Nested%20%253A%20%26%20caf%C3%A9/" in nested_url
        page.reload()
        expect(files.get_by_role("heading", name=f"ytdlp/{nested.name}/", level=1, exact=True)).to_be_visible()
        expect(files.locator("body > header")).to_have_count(0)
        expect(files.locator(".toolbar #download-zip")).to_be_visible()
        frame = page.locator("#main-frame")
        expect(frame).to_have_attribute("data-size-mode", "content")
        # Mobile keeps the controls in a popover outside fullscreen.
        menu = files.get_by_role("button", name="File view", exact=True)

        def open_views():
            if viewport[0] == 390:
                menu.click()
                expect(files.locator("#layouts")).to_be_visible()

        open_views()
        modes = files.get_by_role("group", name="File view", exact=True)
        expect(files.get_by_role("button", name="List view", exact=True)).to_have_attribute("aria-pressed", "true")
        modes.get_by_role("button", name="Enter fullscreen").click()
        expect(page.locator("#main-frame:fullscreen")).to_be_visible()
        active = files.locator('#layouts [aria-pressed="true"]')
        expect(active).to_have_attribute("data-layout", "fullscreen")
        expect(files.locator(".directory-list")).to_be_visible()
        expect(page).to_have_url(nested_url)
        files.get_by_role("link", name="note.txt", exact=True).click()
        preview = files.get_by_role("region", name="File preview", exact=True)
        expect(preview).to_be_visible()
        expect(frame).to_have_attribute("data-size-mode", "viewport")
        source = preview.frame_locator('iframe[name="file-preview"]').locator("pre.archivebox-text-preview")
        expect(source).to_be_visible()
        expect(source).to_have_text("saved folder content")
        expect(files.locator("html:fullscreen")).to_be_visible()
        expect(active).to_have_attribute("data-layout", "fullscreen")
        if viewport[0] == 390:
            expect(files.locator(".toolbar")).to_be_hidden()
            assert require(preview.bounding_box())["y"] == 0
            # This file was opened after entering fullscreen. Back follows
            # the file selection to its directory first.
            page.go_back()
            expect(page).to_have_url(nested_url)
            expect(files.locator(".toolbar")).to_be_visible()
            files.get_by_role("link", name="note.txt", exact=True).click()
        else:
            files.get_by_role("button", name="Exit fullscreen").click()
        expect(page.locator(":fullscreen")).to_have_count(0)
        expect(active).to_have_attribute("data-layout", "split")
        expect(source).to_have_text("saved folder content")
        assert page.context.pages == [page]
        expect(files.locator("#breadcrumbs a")).to_have_text(["Files", "ytdlp", nested.name])
        expect(files.locator("#breadcrumbs").get_by_role("link", name="Files", exact=True)).to_be_visible()
        expect(files.locator("[data-snapshot-page] svg")).to_be_visible()
        expect(files.locator("#file-count")).to_have_count(0)
        expect(files.locator("#filename")).to_have_text("note.txt")
        expect(files.locator("#filename")).to_be_visible()
        expect(files.locator("#download-zip")).to_be_hidden()
        with page.expect_download() as original:
            files.locator(".toolbar #download").click()
        assert original.value.path().read_bytes() == (nested / "note.txt").read_bytes()
        split_url = nested_url + "&browse_mode=split&browse_focus=note.txt"
        expect(page).to_have_url(split_url)
        if viewport[0] == 390:
            expect(files.locator("#layouts")).to_be_hidden()
            assert require(files.locator(".toolbar").bounding_box())["height"] <= 44
        open_views()
        modes.get_by_role("button", name="Enter fullscreen").click()
        expect(active).to_have_attribute("data-layout", "fullscreen")
        expect(files.locator(".listing")).to_be_hidden()
        expect(page).to_have_url(split_url)
        if viewport[0] == 390:
            expect(files.locator(".toolbar")).to_be_hidden()
            # Only the file iframe traverses history. page.go_back() waits
            # for a main-frame navigation, which would unload the viewer.
            page.evaluate("history.back()")
            expect(page.locator(":fullscreen")).to_have_count(0)
            expect(page).to_have_url(split_url)
            expect(source).to_have_text("saved folder content")
        open_views()
        files.get_by_role("button", name="Full preview", exact=True).click()
        expect(page.locator(":fullscreen")).to_have_count(0)
        expect(active).to_have_attribute("data-layout", "preview")
        expect(page).to_have_url(nested_url + "&browse_mode=preview&browse_focus=note.txt")
        expect(files.locator("#breadcrumbs")).to_be_visible()
        expect(files.locator("#filename")).to_be_visible()
        page.reload()
        expect(source).to_have_text("saved folder content")
        expect(files.locator(".listing")).to_be_hidden()
        expect(frame).to_have_attribute("data-size-mode", "content")
        page.go_back()
        expect(page).to_have_url(split_url)
        expect(files.locator(".listing")).to_be_visible()
        expect(frame).to_have_attribute("data-size-mode", "viewport")
        files.get_by_role("button", name="Close preview", exact=True).click()
        expect(preview).not_to_be_visible()
        expect(files.locator(".toolbar #download-zip")).to_be_visible()
        expect(files.locator(".toolbar #download")).to_be_hidden()
        expect(frame).to_have_attribute("data-size-mode", "content")
        expect(page).to_have_url(nested_url + "&browse_mode=list&browse_focus=note.txt")
        page.go_back()
        expect(source).to_have_text("saved folder content")
        page.go_back()
        expect(page).to_have_url(nested_url)
        expect(preview).not_to_be_visible()
        # A direct file URL still restores the file and the folder on Back.
        page.goto(f"{shell}#ytdlp/{quote(nested.name)}/note.txt")
        page.reload()
        expect(files.locator("body")).to_contain_text("saved folder content")
        page.go_back()
        expect(page).to_have_url(nested_url)
        expect(files.get_by_role("heading", name=f"ytdlp/{nested.name}/", level=1, exact=True)).to_be_visible()
        expect(files.locator('a[href*="download=zip"]')).to_have_count(0)
        with page.expect_download() as downloaded:
            files.get_by_role("button", name="Download Zip", exact=True).press("Enter")
        assert downloaded.value.failure() is None
        with zipfile.ZipFile(downloaded.value.path()) as archive:
            assert archive.namelist() == ["Nested-3A-caf/note.txt"]
            assert archive.read("Nested-3A-caf/note.txt") == b"saved folder content"
        assert page.url == nested_url
        files.get_by_role("link", name="↩ Up One Level", exact=True).click()
        expect(page).to_have_url(f"{shell}#ytdlp/?files=1")
        page.go_back()
        expect(page).to_have_url(nested_url)
        expect(files.get_by_role("heading", name=f"ytdlp/{nested.name}/", level=1, exact=True)).to_be_visible()
        page.go_forward()
        expect(page).to_have_url(f"{shell}#ytdlp/?files=1")
        expect(files.get_by_role("heading", name="ytdlp/", level=1, exact=True)).to_be_visible()
        files.get_by_role("link", name="↩ Up One Level", exact=True).click()
        expect(page).to_have_url(f"{shell}#?files=1")
        expect(files.get_by_role("heading", name="/", level=1, exact=True)).to_be_visible()
        # Generated file views share the outer page's scroll, including when
        # navigation shrinks the directory below the selected preview's minimum.
        child = page.locator("#main-frame").element_handle().content_frame()
        assert child is not None
        child.wait_for_function(
            "minimum => Math.abs(innerHeight - Math.max(Math.ceil(document.body.getBoundingClientRect().height), minimum)) <= 1",
            arg=viewport[1] * 0.4,
        )
        frame_box = page.locator("#main-frame-wrapper").bounding_box()
        assert frame_box is not None
        assert frame_box["height"] > viewport[1]
        assert child.evaluate("document.documentElement.scrollHeight <= innerHeight + 1 && scrollY === 0")
        assert page.evaluate("document.documentElement.scrollHeight > innerHeight")
        header = page.locator("header").bounding_box()
        assert header is not None
        assert frame_box["y"] >= header["y"] + header["height"] - 1
        page.evaluate("scrollTo(0, 0)")
        page.screenshot(path=str(tmp_path / "file-browser-long.png"))
        page.mouse.move(viewport[0] / 2, viewport[1] / 2)
        page.mouse.wheel(0, 10000)
        page.wait_for_function("scrollY > 0")
        assert child.evaluate("scrollY") == 0
        standalone = browser.new_page(viewport={"width": viewport[0], "height": viewport[1]})
        standalone.goto(child.url)
        expect(standalone.get_by_role("heading", name="/", level=1, exact=True)).to_be_visible()
        # The standalone browser keeps its toolbar outside the scrolling file pane.
        listing = standalone.get_by_role("region", name="Files", exact=True)
        assert listing.evaluate("(pane) => pane.scrollHeight > pane.clientHeight")
        listing.hover()
        standalone.mouse.wheel(0, 600)
        standalone.wait_for_function("document.querySelector('.listing').scrollTop > 0")
        assert standalone.evaluate("scrollY") == 0
        standalone.close()
        files.get_by_role("link", name="ytdlp/", exact=True).click()
        expect(files.get_by_role("heading", name="ytdlp/", level=1, exact=True)).to_be_visible()
        child = page.locator("#main-frame").element_handle().content_frame()
        assert child is not None
        child.wait_for_function(
            "minimum => Math.abs(innerHeight - Math.max(Math.ceil(document.body.getBoundingClientRect().height), minimum)) <= 1",
            arg=viewport[1] * 0.4,
        )
        assert require(page.locator("#main-frame-wrapper").bounding_box())["height"] < frame_box["height"]
        assert child.evaluate("document.documentElement.scrollHeight <= innerHeight + 1 && scrollY === 0")
        header = page.locator("header").bounding_box()
        assert header is not None
        assert require(page.locator("#main-frame").bounding_box())["y"] >= header["y"] + header["height"] - 1
        page.screenshot(path=str(tmp_path / "file-browser.png"))
        files.get_by_role("link", name="⌂ Snapshot Page", exact=True).click()
        expect(page).to_have_url(shell)
        expect(page.locator("header .header-toggle")).to_have_count(1)
        assert page.frame_locator("#main-frame").locator("#main-frame").count() == 0
        # Old breadcrumb URLs carried a preview layout without a selected file.
        page.goto(nested_url + "&browse_mode=preview")
        expect(files.get_by_role("link", name="note.txt", exact=True)).to_be_visible()
        expect(preview).to_be_hidden()
        files.get_by_role("link", name="note.txt", exact=True).click()
        open_views()
        files.get_by_role("button", name="Full preview", exact=True).click()
        expect(source).to_have_text("saved folder content")
        files.locator("#breadcrumbs a").last.click()
        expect(page).to_have_url(nested_url + "&browse_mode=list")
        expect(files.get_by_role("link", name="note.txt", exact=True)).to_be_visible()
        expect(preview).to_be_hidden()
        browser.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("filename", ["styles.css", "README.md"])
@pytest.mark.parametrize("single_origin", [False, True])
def test_full_preview_scrolls_with_file_toolbar(snapshot, live_server, browser_runtime, filename, single_origin):
    import re
    import shutil
    from pathlib import Path

    from archivebox.core.routes_util import get_snapshot_host

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=live_server.url if single_origin else f"http://archivebox.localhost:{port}")
    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    source = (
        Path(__file__).parents[2] / filename if filename == "README.md" else Path(__file__).parent / "fixtures/crontab-resources" / filename
    )
    snapshot.output_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, snapshot.output_dir / source.name)
    host = get_snapshot_host(str(snapshot.id)).split(":")[0]
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=[*browser_runtime["chrome_args"], f"--host-resolver-rules=MAP {host} 127.0.0.1"],
        )
        page = browser.new_page(viewport={"width": 844, "height": 390})
        root = f"{live_server.url}/snapshot/{snapshot.pk.hex}/" if single_origin else f"http://{host}:{port}/"
        page.goto(f"{root}?files=1&browse_mode=preview&browse_focus={source.name}")
        toolbar = page.locator(".toolbar")
        viewer = page.frame_locator("#content iframe")
        preview = viewer.locator("pre.archivebox-text-preview")
        if filename == "README.md":
            page.get_by_role("button", name="Article", exact=True).click()
            if single_origin:
                preview = viewer.locator("body")
                expect(preview).to_contain_text("ArchiveBox")
            else:
                document = viewer.locator("iframe.document-preview")
                expect(document).to_have_attribute("sandbox", "allow-same-origin")
                preview = document.content_frame.locator("body")
        expect(preview).to_be_visible()
        if single_origin:
            assert page.locator("#content iframe").evaluate("frame => frame.contentDocument === null")
        expect(page.locator("#content")).to_have_attribute("style", re.compile("--preview-height:"))
        assert page.evaluate("document.documentElement.scrollHeight > innerHeight + 240")
        for fullscreen in (False, True):
            if fullscreen:
                page.get_by_role("button", name="Enter fullscreen").click()
                expect(page.locator("html:fullscreen")).to_be_visible()
            # Wheel over the actual file. Scrolling the outer window directly
            # would miss a second scrollbar inside the preview.
            expect(toolbar).to_be_in_viewport()
            page.mouse.move(620, 240)
            page.mouse.wheel(0, 240)
            # The toolbar leaves the viewport before the wheel scroll finishes.
            # Wait for the full distance before reversing or changing layout.
            expect(page.locator("html")).to_have_js_property("scrollTop", 240)
            expect(toolbar).not_to_be_in_viewport()
            expect(preview).to_be_in_viewport()
            page.mouse.wheel(0, -240)
            expect(page.locator("html")).to_have_js_property("scrollTop", 0)
            expect(toolbar).to_be_in_viewport()
        page.get_by_role("button", name="Split view").click()
        expect(page.locator(".listing")).to_be_visible()
        # Leaving fullscreen resizes the iframe asynchronously. Hover the
        # settled split pane so the wheel reaches the file after the resize.
        page.locator("#content iframe").hover()
        page.mouse.wheel(0, 240)
        expect(viewer.locator("html")).to_have_js_property("scrollTop", 240)
        expect(toolbar).to_be_in_viewport()
        browser.close()


@pytest.mark.django_db(transaction=True)
def test_snapshot_file_sort_survives_grid_and_history(snapshot, live_server, browser_runtime):
    import json
    import shutil
    from pathlib import Path

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    folder = snapshot.output_dir / "responses/all"
    folder.mkdir(parents=True)
    fixtures = Path(__file__).parent / "fixtures"
    shutil.copyfile(fixtures / "crontab-resources/styles.css", folder / "large.css")
    shutil.copyfile(fixtures / "site-navigation/style.css", folder / "small.css")
    shutil.copyfile(fixtures / "redirected-image/image.png", folder / "image.png")
    # Grid metadata may describe a different MIME type than the list column.
    (folder.parent / "index.jsonl").write_text(json.dumps({"path": "all/small.css", "mimeType": "application/octet-stream"}))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=[*browser_runtime["chrome_args"], "--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
        )
        page = browser.new_page()
        page.goto(f"http://web.archivebox.localhost:{port}{snapshot.get_absolute_url()}#responses/all/?files=1&browse_mode=grid")
        files = page.frame_locator("#main-frame")
        expect(files.locator("#gallery .tile")).to_have_count(3)
        files.get_by_role("button", name="List view").click()
        listing = page.url.split("#")[0] + "#responses/all/?files=1&browse_mode=list"
        expect(page).to_have_url(listing)
        rows = files.locator("#entries tr[data-name] .entry-name")
        files.locator("th.size").click(position={"x": 5, "y": 5})
        expect(rows).to_have_text(["small.css", "image.png", "large.css"])
        expect(page).to_have_url(listing + "&browse_sort=size")
        files.get_by_role("button", name="Type", exact=True).click()
        expect(rows).to_have_text(["image.png", "small.css", "large.css"])
        files.get_by_role("button", name="Type", exact=True).click()
        expect(page).to_have_url(listing + "&browse_sort=-type,size")
        expect(rows).to_have_text(["small.css", "large.css", "image.png"])
        page.reload()
        expect(rows).to_have_text(["small.css", "large.css", "image.png"])
        expect(files.locator("th.type")).to_have_attribute("aria-sort", "descending")
        page.go_back()
        expect(page).to_have_url(listing + "&browse_sort=type,size")
        expect(rows).to_have_text(["image.png", "small.css", "large.css"])
        expect(files.locator("#entries tr").first).to_have_class("directory-entry parent")
        browser.close()


@pytest.mark.django_db(transaction=True)
def test_scoped_file_browser_keeps_originals_and_only_previews_saved_images(snapshot, live_server, browser_runtime):
    import hashlib
    import json
    from pathlib import Path

    from archivebox.core.models import ArchiveResult
    from archivebox.core.routes_util import get_snapshot_host

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    host = get_snapshot_host(str(snapshot.id)).split(":")[0]
    root = f"http://{host}:{port}/"
    image = (Path(__file__).parents[2] / "publicsite/assets/social-card.png").read_bytes()
    markdown = b"# Saved article\n\n![Saved](https://archivebox.io/social%20card.png)\n\n<iframe src='https://archivebox.io/'></iframe>"
    documents = {
        "defuddle": {"content.md": markdown, "content.txt": b"Saved article"},
        "readability": {"content.txt": b"Another extraction"},
        "wget": {"archivebox.io/social card.png": image},
        "screenshot": {"screenshot.png": image},
        "mercury": {"content.txt": b"Incomplete"},
    }
    inventory = []
    for plugin, outputs in documents.items():
        for name, body in outputs.items():
            path = snapshot.output_dir / plugin / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(body)
            inventory.append({"path": f"{plugin}/{name}", "hash": hashlib.sha256(body).hexdigest(), "size": len(body)})
        ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin=plugin,
            status="failed" if plugin == "mercury" else "succeeded",
            output_str=next(iter(outputs)),
            output_files={name: {"size": len(body)} for name, body in outputs.items()},
        )
    hashes = snapshot.output_dir / "hashes/hashes.json"
    hashes.parent.mkdir(exist_ok=True)
    hashes.write_text(json.dumps({"files": inventory}))

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=[*browser_runtime["chrome_args"], f"--host-resolver-rules=MAP {host} 127.0.0.1"],
        )
        page = browser.new_page()
        requests = []
        page.on("request", lambda req: requests.append(req.url))
        # A selection outside this view cannot expand the scope.
        page.goto(root + "?files=1&browse_selection=article&browse_focus=mercury%2Fcontent.txt")
        expect(page.locator("#filename")).to_have_text("defuddle/content.md")
        expect(page.locator("#file-count")).to_have_count(0)
        reader = page.frame_locator("#content iframe").frame_locator("iframe.document-preview")
        expect(reader.locator("h1")).to_have_text("Saved article")
        assert reader.locator("img").evaluate("async img => { await img.decode(); return img.naturalWidth > 0; }")
        assert reader.locator("iframe").count() == 0
        assert all(url.startswith(root) for url in requests)
        page.get_by_role("button", name="Split view").click()
        expect(page.locator("#entries .entry-name")).to_have_text(
            ["defuddle/content.md", "defuddle/content.txt", "readability/content.txt"],
        )
        with page.expect_download() as download:
            page.get_by_role("button", name="Download", exact=True).click()
        assert download.value.suggested_filename == "content.md"
        assert download.value.path().read_bytes() == markdown
        page.get_by_text("readability/content.txt", exact=True).click()
        expect(page.frame_locator("#content iframe").locator("pre")).to_have_text("Another extraction")
        expect(page.locator("#file-views")).to_have_count(0)
        page.get_by_role("button", name="List view").click()
        with page.expect_download() as download:
            page.locator(".toolbar #download-zip").click()
        with zipfile.ZipFile(download.value.path()) as archive:
            assert {name.split("/", 1)[1] for name in archive.namelist()} == {
                "defuddle/content.md",
                "defuddle/content.txt",
                "readability/content.txt",
            }
        page.goto(root + "?files=1&browse_selection=gallery")
        expect(page.locator(".toolbar #download-zip")).to_be_visible()
        expect(page.locator("#file-views")).to_have_count(0)
        expect(page.locator("#gallery .tile")).to_have_count(1)
        expect(page.locator("#gallery .fullscreen")).to_have_count(0)
        page.get_by_role("button", name="Enter fullscreen").click()
        expect(page.locator("html:fullscreen")).to_be_visible()
        expect(page.locator("body")).to_have_attribute("data-layout", "grid")
        expect(page.locator("#preview")).to_be_hidden()
        page.get_by_role("button", name="Exit fullscreen").click()
        expect(page.locator(":fullscreen")).to_have_count(0)
        expect(page.locator("#empty")).to_be_hidden()
        expect(page.locator("#gallery .details")).to_contain_text("×2")
        # Reopening a shared Gallery preview should still close back to the grid.
        page.locator("#gallery .tile > a").click()
        expect(page.locator("#content iframe")).to_be_visible()
        page.reload()
        expect(page.locator("#content iframe")).to_be_visible()
        page.locator("#close").click()
        expect(page.locator("body")).to_have_attribute("data-layout", "grid")
        page.get_by_role("button", name="List view").click()
        expect(page.locator("#entries .entry-name")).to_have_text(["screenshot/screenshot.png", "wget/archivebox.io/social card.png"])
        page.goto(root + "?files=1")
        expect(page.locator("#file-views")).to_have_count(0)
        expect(page.get_by_text("defuddle/", exact=True)).to_be_visible()
        assert page.locator("#entries .entry-name").filter(has_text="content.md").count() == 0

        # A primary preview can also be in Gallery. Selecting its card must
        # open the plugin's full card, including on a shared link.
        from archivebox.plugins.discovery import get_plugin_catalog

        page.goto(root + "index.html#screenshot")
        viewer = page.frame_locator("#main-frame")
        expect(viewer.locator("#file-views")).to_have_count(0)
        if get_plugin_catalog()["screenshot"].manifest.get("snapshot_files"):
            expect(viewer.locator("body")).to_have_attribute("data-layout", "preview")
            expect(viewer.locator("#entries .entry-name")).to_have_text(["../", "screenshot.png"])
            card_frame = viewer.locator("#content iframe")
            expect(card_frame).to_be_visible()
            frame_url = card_frame.get_attribute("src") or ""
            assert "card=screenshot" in frame_url and "previewer=" not in frame_url
            viewer = viewer.frame_locator("#content iframe")
            expect(viewer.locator("body")).not_to_have_css("overflow", "clip")
        capture = viewer.locator("img.screenshot-fullscreen")
        expect(capture).to_be_visible()
        assert capture.evaluate("async img => { await img.decode(); return img.naturalWidth > 0; }")
        browser.close()


@pytest.mark.django_db(transaction=True)
def test_citation_previewer_search_and_permalinks(snapshot, live_server, browser_runtime):
    import json

    from archivebox.core.models import ArchiveResult
    from archivebox.plugins.discovery import get_snapshot_role_names

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])

    # Preserve the file bookmark for the Earth-Moon paper. Its author list
    # is taller than the viewport, then shrinks to a single row when filtered.
    authors = (
        "Houraa Daher",
        "Brian K. Arbic",
        "J. G. Williams",
        "Joseph K. Ansong",
        "Dale H. Boggs",
        "Malte Müller",
        "Michael Schindelegger",
        "Jacqueline Austermann",
    )
    work = {
        "title": "Long‐Term Earth‐Moon Evolution With High‐Level Orbit and Ocean Tide Models",
        "doi": "https://doi.org/10.1029/2021je006875",
        "authorships": [{"author": {"display_name": name}} for name in authors],
    }
    output = snapshot.output_dir / "citationgraph/ScholarlyArticle.jsonld"
    output.parent.mkdir(parents=True)
    output.write_text(
        json.dumps(
            {
                "@context": "https://schema.org",
                "@graph": [
                    {
                        "@type": "ScholarlyArticle",
                        "@id": work["doi"],
                        "url": work["doi"],
                        "identifier": work["doi"],
                        "headline": work["title"],
                        "author": [{"@type": "Person", "name": name} for name in authors],
                    },
                ],
            },
        ),
    )
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="citationgraph",
        status=ArchiveResult.StatusChoices.SUCCEEDED,
        output_str=output.name,
        output_files={output.name: {"size": output.stat().st_size, "mimetype": "application/ld+json"}},
    )
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=[*browser_runtime["chrome_args"], "--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
        )
        page = browser.new_page(viewport={"width": 844, "height": 390})
        page.goto(f"http://web.archivebox.localhost:{port}{snapshot.get_absolute_url()}#citationgraph/ScholarlyArticle.jsonld")
        frame = page.locator("#main-frame")
        viewer = frame.content_frame
        assert "citationgraph" in get_snapshot_role_names("files")
        expect(viewer.locator("body")).to_have_attribute("data-layout", "preview")
        expect(viewer.locator("#filename")).to_have_text("ScholarlyArticle.jsonld")
        expect(viewer.locator(".preview-mode a")).to_have_text(["Citations", "JSON-LD", "Source"])
        viewer = viewer.frame_locator('iframe[name="file-preview"]')
        expect(viewer.locator("body > header")).to_be_hidden()
        expect(viewer.locator(".author")).to_have_count(len(authors))
        # Metadata renders before graph initialization. Check the actual
        # interactive paper as well so an empty renderer cannot pass.
        paper = viewer.frame_locator("#map").locator(".primary")
        expect(paper.locator(".paperTitle")).to_have_text(work["title"])
        expect(paper.locator(".byline")).to_contain_text(authors[0])
        expect(viewer.locator("h2")).to_have_text(work["title"])
        expect(frame).to_have_attribute("data-size-mode", "content")
        document = require(viewer.locator("html").element_handle())
        graph = require(document.owner_frame())
        search = viewer.get_by_role("searchbox")
        for query, count in (("", len(authors)), ("Arbic", 1), ("", len(authors))):
            search.fill(query)
            expect(viewer.locator(".author")).to_have_count(count)
            # Chromium can pause animation frames when the search results
            # move this iframe below the viewport. Measure layout on a timer.
            graph.wait_for_function(
                "Math.abs(innerHeight - document.body.getBoundingClientRect().height) <= 1 && document.documentElement.scrollHeight <= innerHeight + 1",
                polling=100,
                timeout=5000,
            )
        listing = frame.content_frame
        # The file filter belongs to the listing, hidden in Preview.
        listing.get_by_role("button", name="Split view", exact=True).click()
        listing.locator("#search").fill("scholarly")
        search.fill("Arbic")
        page.wait_for_function("location.hash.includes('previewer_filter=Arbic') && location.hash.includes('browse_filter=scholarly')")
        page.reload()
        expect(listing.locator("#search")).to_have_value("scholarly")
        # The preview stays open even when the file filter hides every row.
        expect(listing.locator("#entries .entry-name")).to_have_text([output.name])
        expect(search).to_have_value("Arbic")
        expect(viewer.locator(".author")).to_have_count(1)
        listing.locator('[data-view="source"]').click()
        expect(viewer.locator("pre.archivebox-text-preview")).to_contain_text("10.1029")
        assert "previewer_filter" not in page.url
        browser.close()


@pytest.mark.django_db(transaction=True)
def test_document_preview_uses_saved_response_images(snapshot, live_server, browser_runtime):
    import hashlib
    import json
    from pathlib import Path

    from archivebox.core.routes_util import build_snapshot_url

    set_machine_config(BASE_URL=f"http://archivebox.localhost:{urlsplit(live_server.url).port}")
    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    url = "https://archivebox.io/assets/icon.png?resize=192,192"
    # Responsive sites often save only a srcset candidate, with no response for src.
    documents = {
        "defuddle/content.html": f'<img src="https://archivebox.io/assets/icon.png" srcset="{url} 192w" alt="Icon">',
        "readability/content.md": f"![Icon]({url})",
    }
    image = (Path(__file__).parents[2] / "publicsite/assets/icon.png").read_bytes()
    record = {"url": url, "method": "GET", "status": 200, "path": "./all/captured.png"}
    files = {
        **{name: source.encode() for name, source in documents.items()},
        "responses/all/captured.png": image,
        "responses/index.jsonl": json.dumps(record).encode(),
    }
    inventory = []
    for name, body in files.items():
        path = snapshot.output_dir / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(body)
        inventory.append({"path": name, "hash": hashlib.sha256(body).hexdigest(), "size": len(body)})
    hashes = snapshot.output_dir / "hashes/hashes.json"
    hashes.parent.mkdir(exist_ok=True)
    hashes.write_text(json.dumps({"files": inventory}))

    root = build_snapshot_url(str(snapshot.id), "").rstrip("/") + "/"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=[*browser_runtime["chrome_args"], f"--host-resolver-rules=MAP {urlsplit(root).hostname} 127.0.0.1"],
        )
        page = browser.new_page()
        requests = []
        page.on("request", lambda req: requests.append(req.url))
        for name, source in documents.items():
            page.goto(root + name + "?preview=1&raw=1&previewer=article")
            reader = page.frame_locator("iframe.document-preview")
            expect(reader.locator('img[alt="Icon"]')).to_have_count(1)
            assert reader.locator("img").evaluate("async img => { await img.decode(); return img.naturalWidth; }") == 192
            page.get_by_role("button", name="Source").click()
            expect(page.locator("pre.archivebox-text-preview")).to_have_text(source)
        assert all(url.startswith(root) for url in requests)
        browser.close()
