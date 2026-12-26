"""ZIP outputs use the generic static-file explorer and bounded range reads."""

from archivebox.tests import require
import zipfile
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from archivebox.tests.conftest import localhost_session


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("mode", ["safe-onedomain-nojsreplay", "safe-subdomains-fullreplay"])
def test_zip64_browser_seeks_saved_output_from_any_plugin(snapshot, live_server, browser_runtime, mode):
    from archivebox.core.routes_util import build_snapshot_url
    from archivebox.machine.models import Machine

    port = urlsplit(live_server.url).port
    machine = Machine.current()
    machine.config = {**machine.config, "BASE_URL": f"http://archivebox.localhost:{port}", "SERVER_SECURITY_MODE": mode}
    machine.save(update_fields=["config"])
    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    output = snapshot.output_dir / "staticfile" / "nested" / "contents.zip"
    output.parent.mkdir(parents=True)
    # A short directory can fit in the last range even when the archive does not.
    short = output.with_name("short.zip")
    with zipfile.ZipFile(short, "w") as archive:
        archive.writestr("readme.txt", "Saved file listing")
        archive.writestr("data.txt", b"x" * 100_000)
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("folder/readme.txt", "Seekable ZIP64 preview content")
        archive.writestr("folder/page.html", '<script>document.title="unsafe"</script>')
        archive.writestr("../unsafe.txt", "never listed")
        for i in range(65536):
            archive.writestr(f"bulk/{i}.txt", "ZIP64 entry")
    listing = build_snapshot_url(str(snapshot.id), "staticfile/nested/").rstrip("/") + "/?files=1"
    host = urlsplit(listing).hostname
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=[*browser_runtime["chrome_args"], f"--host-resolver-rules=MAP {host} 127.0.0.1"],
        )
        page = browser.new_page()
        reads = []
        page.on(
            "response",
            lambda response: (
                reads.append((response.status, response.request.headers.get("range"), response.headers.get("content-length")))
                if response.request.headers.get("range")
                else None
            ),
        )
        response = page.goto(listing)
        assert response is not None
        assert response.status == 200
        assert "script-src 'none'" not in response.headers.get("content-security-policy", "")
        with page.expect_navigation() as opened:
            page.locator(".directory-link").filter(has_text="short.zip").click()
        if mode == "safe-onedomain-nojsreplay":
            for document in (response, opened.value):
                assert document is not None
                csp = document.headers["content-security-policy"]
                assert "'nonce-" in csp
                assert "'unsafe-inline'" not in csp.split("script-src ", 1)[1].split(";", 1)[0]
            assert response.headers["content-security-policy"] != opened.value.headers["content-security-policy"]
        expect(page.locator("#entries")).to_contain_text("readme.txt")
        size = short.stat().st_size
        assert reads == [(206, f"bytes={size - 65557}-{size - 1}", "65557")]
        page.get_by_role("button", name="readme.txt", exact=True).click()
        expect(page.locator("#content")).to_have_text("Saved file listing")
        reads.clear()
        page.goto(listing)
        page.locator(".directory-link").filter(has_text="contents.zip").click()
        expect(page.locator("#entries")).to_contain_text("folder")
        expect(page.locator("#entries")).not_to_contain_text("unsafe.txt")
        expect(page.locator("body > header")).to_have_count(0)
        page.get_by_role("button", name="folder", exact=False).click()
        with page.expect_download() as folder:
            page.locator(".toolbar #download-zip").click()
        with zipfile.ZipFile(folder.value.path()) as archive:
            assert sorted(archive.namelist()) == ["folder/page.html", "folder/readme.txt"]
            assert archive.read("folder/readme.txt") == b"Seekable ZIP64 preview content"
        page.get_by_role("button", name="readme.txt", exact=True).click()
        expect(page.locator("#content")).to_have_text("Seekable ZIP64 preview content")
        page.get_by_role("button", name="page.html", exact=True).click()
        expect(page.locator("#content pre")).to_contain_text("<script>")
        expect(page.locator("#content pre script")).to_have_count(0)
        assert page.title() == "contents.zip"
        assert reads and all(status == 206 and byte_range for status, byte_range, _ in reads)
        assert max(int(length) for _, _, length in reads) <= 256 * 1024
        assert sum(int(length) for _, _, length in reads) < output.stat().st_size
        expect(page.locator("#error")).to_be_empty()
        browser.close()


@pytest.mark.django_db(transaction=True)
def test_folder_and_zip_share_source_previews(snapshot, live_server, browser_runtime):
    from pathlib import Path

    from archivebox.core.routes_util import get_snapshot_host
    from archivebox.machine.models import Machine

    port = urlsplit(live_server.url).port
    machine = Machine.current()
    machine.config = {**machine.config, "BASE_URL": f"http://archivebox.localhost:{port}"}
    machine.save(update_fields=["config"])
    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    root = snapshot.output_dir / "staticfile"
    root.mkdir(parents=True)
    files = {
        "page.html": '<a href=https://archivebox.io/#features>ArchiveBox</a><span class="label">Saved</span>',
        "config.json": '{"title": "</pre><script>bad()</script>", "count": 42}',
        "events.jsonl": '{"ok": true}\n{"ok": false}\n',
        "a.sh": '#!/bin/sh\necho "$HOME"\n',
        "server.log": "INFO ready\nERROR missing file",
        "kvm.conf": 'path="/dev/kvm" # device',
        "hello.py": 'def hello():\n    return "hello"\n',
        "app.js": 'const x = "https://archivebox.io/"; // URL',
        "stable-commits": 'KERNEL_HOST_BRANCH="master"\n',
    }
    picture = Path(__file__).parents[2] / "publicsite/assets/social-card.png"
    (root / picture.name).write_bytes(picture.read_bytes())
    with zipfile.ZipFile(root / "source.zip", "w", zipfile.ZIP_DEFLATED) as archive:
        archive.write(picture, picture.name)
        for name, text in files.items():
            (root / name).write_text(text)
            archive.write(root / name, name)
    host = get_snapshot_host(str(snapshot.id)).split(":")[0]
    base = f"http://{host}:{port}/staticfile/"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=[*browser_runtime["chrome_args"], f"--host-resolver-rules=MAP {host} 127.0.0.1"],
        )
        page = browser.new_page()
        for path in ("?files=1", "source.zip?preview=1"):
            page.goto(base + path)
            expect(page.locator("#entries")).to_contain_text("config.json")
            page.get_by_role("button", name="Icon grid").click()
            tile = page.locator("#gallery .tile").filter(has_text=picture.name)
            tile.locator("img").scroll_into_view_if_needed()
            page.wait_for_function("document.querySelector('#gallery img')?.naturalWidth > 0")
            with page.expect_download() as saved:
                tile.locator(".entry-download").click()
            assert saved.value.path().read_bytes() == picture.read_bytes()
            tile.locator("img").locator("..").click()
            expect(page.locator("#filename")).to_have_text(picture.name)
            page.get_by_role("button", name="List view").click()
            page.get_by_role("button", name="Size", exact=True).click()
            page.get_by_role("searchbox", name="Filter files").fill("KVM")
            expect(page.locator("#entries .entry-name:visible")).to_have_text(["kvm.conf"])
            page.get_by_role("searchbox", name="Filter files").clear()
            for name, text in files.items():
                page.locator(".entry-name").and_(page.get_by_text(name, exact=True)).click()
                # The directory embeds the server viewer. ZIP members have
                # no HTTP URL and use the same highlighter on decoded text.
                pre = (
                    page.frame_locator("#content iframe").locator("pre.archivebox-text-preview")
                    if path == "?files=1"
                    else page.locator("#content pre")
                )
                expect(pre).to_have_text(text)
                assert pre.text_content() == text
                if name == "page.html":
                    assert pre.locator(".syntax-keyword").all_text_contents() == ["<a", "</a", "<span", "</span"]
                assert pre.locator("span").count() > 0
                assert not pre.locator("script").count()
            with page.expect_download() as saved:
                page.get_by_role("button", name="Download", exact=True).click()
            assert saved.value.path().read_bytes() == files["stable-commits"].encode()
            page.get_by_role("button", name="Close preview").click()
            expect(page.locator("#preview")).to_be_hidden()
        for name, text in files.items():
            if "." in name:
                page.goto(base + name + "?preview=1&raw=1")
                pre = page.locator("pre.archivebox-text-preview")
                expect(pre).to_have_text(text)
                assert pre.text_content() == text
                assert pre.locator("span").count() > 0
                assert not pre.locator("script").count()
        browser.close()


@pytest.mark.django_db(transaction=True)
def test_directory_filter_and_row_downloads(snapshot, live_server, browser_runtime):
    from archivebox.core.routes_util import get_snapshot_host
    from archivebox.machine.models import Machine

    port = urlsplit(live_server.url).port
    machine = Machine.current()
    machine.config = {**machine.config, "BASE_URL": f"http://archivebox.localhost:{port}"}
    machine.save(update_fields=["config"])
    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    root = snapshot.output_dir / "dropbox" / "files"
    (root / "nested").mkdir(parents=True)
    (root / "note.txt").write_text("raw file download")
    (root / "small.html").write_text('<script>document.title="unsafe"</script><p>Inert preview</p>')
    (root / "picture.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32"><rect width="32" height="32" fill="blue"/></svg>',
    )
    (root / "large.txt").write_bytes(b"x" * (100 * 1024))
    (root / "nested" / "child.txt").write_text("folder member")
    host = get_snapshot_host(str(snapshot.id)).split(":")[0]
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=[*browser_runtime["chrome_args"], f"--host-resolver-rules=MAP {host} 127.0.0.1"],
        )
        page = browser.new_page(accept_downloads=True, locale="tr-TR")
        listing_url = f"http://{host}:{port}/dropbox/files/?files=1"
        listing = page.goto(listing_url)
        assert listing is not None
        assert "download=zip" not in listing.text()
        expect(page.locator('a[href*="download=zip"]')).to_have_count(0)
        expect(page.locator(".entry-download")).to_have_count(5)
        assert page.evaluate("navigator.language") == "tr-TR"
        page.get_by_role("searchbox", name="Filter files").fill("PICTURE")
        expect(page.locator(".directory-entry:not(.parent):visible .entry-name")).to_have_text(["picture.svg"])
        page.get_by_role("searchbox", name="Filter files").fill("")
        expect(page.locator('pre[data-url="note.txt?raw=1"]')).to_have_text("raw file download")
        expect(page.locator('pre[data-url="small.html?raw=1"]')).to_contain_text('<script>document.title="unsafe"</script>')
        assert page.title() != "unsafe"
        assert set(page.locator(".directory-entry").evaluate_all("rows => rows.map(row => row.getBoundingClientRect().height)")) == {50}
        assert len(set(page.locator(".entry-name").evaluate_all("names => names.map(name => name.getBoundingClientRect().left)"))) == 1
        assert page.locator("main").evaluate(
            "node => node.getBoundingClientRect().width === innerWidth && node.getBoundingClientRect().left === 0",
        )
        assert page.locator('pre[data-url="large.txt?raw=1"]').count() == 0
        page.wait_for_function('document.querySelector("img.entry-preview").naturalWidth === 32')
        expect(page.locator(".entry-type").filter(has_text="image/svg+xml")).to_have_count(1)
        names = page.locator(".directory-entry:not(.parent) .entry-name")
        page.get_by_role("button", name="Size", exact=True).click()
        expect(names).to_have_text(["nested/", "note.txt", "small.html", "picture.svg", "large.txt"])
        page.get_by_role("button", name="Size", exact=True).click()
        expect(names).to_have_text(["nested/", "large.txt", "picture.svg", "small.html", "note.txt"])
        page.get_by_role("button", name="Type", exact=True).click()
        expect(names).to_have_text(["nested/", "picture.svg", "small.html", "large.txt", "note.txt"])
        page.get_by_role("button", name="Name", exact=True).click()
        expect(names).to_have_text(["nested/", "large.txt", "note.txt", "picture.svg", "small.html"])
        page.get_by_role("button", name="Name", exact=True).click()
        expect(names).to_have_text(["nested/", "small.html", "picture.svg", "note.txt", "large.txt"])
        page.get_by_role("searchbox", name="Filter files").fill("NOTE")
        expect(page.locator(".directory-entry:not(.parent):visible")).to_have_count(1)
        expect(page.locator("#breadcrumbs a")).to_have_text(["", "dropbox", "files"])
        expect(page.locator("#breadcrumbs").get_by_role("link", name="Files", exact=True).locator("svg")).to_be_visible()
        expect(page.locator("#file-count")).to_have_count(0)
        expect(page.locator("#empty")).to_be_hidden()
        with page.expect_download() as downloaded:
            page.get_by_role("link", name="Download note.txt", exact=True).click()
        assert downloaded.value.failure() is None
        from pathlib import Path

        assert Path(downloaded.value.path()).read_text() == "raw file download"
        page.get_by_role("searchbox", name="Filter files").fill("")
        with page.expect_download() as downloaded:
            page.get_by_role("button", name="Download nested/", exact=True).press("Enter")
        assert downloaded.value.failure() is None
        with zipfile.ZipFile(downloaded.value.path()) as archive:
            assert archive.namelist() == ["nested/child.txt"]
            assert archive.read("nested/child.txt") == b"folder member"
        with localhost_session() as http:
            direct = http.get(f"http://{host}:{port}/dropbox/files/nested/?files=1&download=zip", timeout=10)
            assert direct.status_code == 200
            assert direct.content == Path(downloaded.value.path()).read_bytes()
        expect(page.locator('a[href*="download=zip"]')).to_have_count(0)
        assert not list(root.rglob("*.zip"))
        (root / "nested" / "file10.txt").write_text("ten")
        (root / "nested" / "file2.txt").write_text("two")
        page.goto(f"http://{host}:{port}/dropbox/files/nested/?files=1")
        expect(names).to_have_text(["child.txt", "file2.txt", "file10.txt"])
        page.get_by_role("button", name="Name", exact=True).click()
        expect(names).to_have_text(["file10.txt", "file2.txt", "child.txt"])
        page.get_by_role("searchbox", name="Filter files").fill("missing")
        expect(page.locator("#empty")).to_be_visible()
        page.locator("#breadcrumbs").get_by_role("link", name="files", exact=True).click()
        expect(page).to_have_url(listing_url + "&layout=list&sort=-name")
        expect(names).to_have_count(5)
        expect(names).to_have_text(["nested/", "small.html", "picture.svg", "note.txt", "large.txt"])
        expect(page.locator("#empty")).to_be_hidden()
        browser.close()


@pytest.mark.django_db(transaction=True)
def test_git_repository_fits_listing_and_readme(snapshot, live_server, browser_runtime, tmp_path):
    import re
    from pathlib import Path

    from abx_dl.output_files import OutputManifest
    from django.core.management import call_command
    from archivebox.core.models import ArchiveResult
    from archivebox.core.routes_util import get_snapshot_host
    from archivebox.machine.models import Machine

    port = urlsplit(live_server.url).port
    machine = Machine.current()
    machine.config = {**machine.config, "BASE_URL": f"http://archivebox.localhost:{port}"}
    machine.save(update_fields=["config"])
    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    repo = snapshot.output_dir / "git"
    repo.mkdir(parents=True)
    readme = repo / "README.md"
    readme.write_bytes(b"![Social card](./docs/card.png)\n\n" + (Path(__file__).parents[2] / "README.md").read_bytes())
    script = Path(__file__).parents[2] / "bin/build.sh"
    (repo / "common.sh").write_bytes(script.read_bytes())
    with zipfile.ZipFile(repo / "repository.zip", "w") as archive:
        archive.write(readme, "README.md")
        archive.write(Path(__file__).parents[2] / "publicsite/assets/social-card.png", "docs/card.png")
        archive.write(script, "common.sh")
        archive.write(script, "docs/" + "long-name-" * 10 + "file")
        archive.write(script, ".gitignore")
        archive.writestr("LICENSE", "Copyright © 2026".encode("utf-16"))
        archive.writestr("binary.txt", bytes(range(256)))
        for path in (Path(__file__).parent / "fixtures/crontab-resources").glob("*"):
            if path.is_file():
                archive.write(path, "docs/" + path.name)
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="git",
        status="succeeded",
        output_str="git/repository.zip",
        output_files=OutputManifest.scan(repo).as_mapping(),
    )
    destination = tmp_path / "site"
    call_command("site_export", query=f"id={snapshot.pk}", format="html", destination=str(destination))
    host = get_snapshot_host(str(snapshot.id)).split(":")[0]
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=[*browser_runtime["chrome_args"], f"--host-resolver-rules=MAP {host} 127.0.0.1"],
        )
        page = browser.new_page(viewport={"width": 1280, "height": 1100})
        page.goto(f"http://{host}:{port}/git/repository.zip?preview=1")
        listing = page.locator("#repository-archive iframe").content_frame
        expect(listing.locator("#entries")).to_contain_text("README.md")
        reader = page.locator("#readme iframe").content_frame
        expect(reader.locator("body")).to_contain_text("ArchiveBox")
        card = reader.get_by_role("img", name="Social card", exact=True)
        expect(card).to_have_attribute("src", re.compile("^data:image/png"))
        assert card.evaluate("async img => { await img.decode(); return img.naturalWidth; }") > 0
        expect(page.locator("#repository-archive")).to_have_css("border-top-width", "1px")
        listing.get_by_role("button", name="Icon grid").click()
        tiles = listing.locator("#gallery .tile")
        expect(tiles).to_have_count(6)
        code = tiles.filter(has_text="common.sh")
        expect(code.locator(".text-preview")).to_contain_text(script.read_text()[:60])
        code.get_by_role("button", name="common.sh", exact=True).click()
        expect(listing.get_by_role("button", name="Split view")).to_have_attribute("aria-pressed", "true")
        expect(listing.locator("#content pre")).to_have_text(script.read_text())
        listing.get_by_role("button", name="List view").click()
        expect(listing.locator("#preview")).to_be_hidden()
        download = listing.get_by_role("link", name="Download ZIP")
        expect(download).to_have_text("ZIP")
        expect(download.locator("svg")).to_be_visible()
        with page.expect_download() as saved:
            download.click()
        assert Path(saved.value.path()).read_bytes() == (repo / "repository.zip").read_bytes()
        listing.locator(".entry").filter(has_text="common.sh").click()
        expect(listing.locator("#content pre")).to_have_text(script.read_text())
        expect(listing.get_by_role("heading", name="repository.zip")).to_have_count(0)
        # Filename, layout and preview actions share one bar above both panes.
        controls = [listing.locator(f".toolbar {selector}").bounding_box() for selector in ["#filename", "#layouts", "#close"]]
        centers = [require(control)["y"] + require(control)["height"] / 2 for control in controls]
        assert max(centers) - min(centers) <= 1
        assert listing.locator("#preview .preview-head").count() == 0
        expect(listing.locator("#close")).to_be_visible()
        listing.locator("#close").click()
        with page.expect_download() as saved:
            listing.get_by_role("button", name="Download common.sh", exact=True).click()
        assert saved.value.suggested_filename == "common.sh"
        assert Path(saved.value.path()).read_bytes() == script.read_bytes()
        expect(listing.locator("#preview")).to_be_hidden()
        for name, text in [(".gitignore", script.read_text()), ("LICENSE", "Copyright © 2026")]:
            listing.locator(".entry").filter(has_text=name).click()
            expect(listing.locator("#content pre")).to_have_text(text)
        listing.locator(".entry").filter(has_text="binary.txt").click()
        expect(listing.locator("#content")).to_contain_text("Preview unavailable")
        listing.locator(".entry").filter(has_text="docs").click()
        listing.locator(".entry").filter(has_text="long-name").click()
        expect(listing.locator("#breadcrumbs button")).to_have_text(["", "docs"])
        root = listing.locator("#breadcrumbs").get_by_role("button", name="Files", exact=True)
        expect(root.locator("svg")).to_be_visible()
        expect(listing.locator("#file-count")).to_have_count(0)
        expect(listing.locator("#content pre")).to_have_text(script.read_text())
        for width in [1280, 390]:
            page.set_viewport_size({"width": width, "height": 900})
            expect(listing.locator("tr.selected .entry span").last).to_have_css("white-space", "nowrap")
            assert listing.locator(".listing").evaluate("el => el.scrollWidth === el.clientWidth")
            assert listing.locator("#filename").evaluate("el => el.scrollWidth > el.clientWidth")
        listing.locator("#close").click()
        root.click()
        for width in [1280, 390, 1050]:
            page.set_viewport_size({"width": width, "height": 900})
            for query in ["", "README"]:
                listing.locator("#search").fill(query)
                expect(listing.locator("#entries tr")).to_have_count(1 if query else 6)
                page.wait_for_function(
                    """() => {
                    const frame = document.querySelector('#repository-archive iframe')
                    const table = frame.contentDocument.querySelector('table')
                    return Math.abs(table.getBoundingClientRect().bottom - frame.clientHeight) <= 2
                }""",
                    timeout=4000,
                )
            page.wait_for_function(
                """() => {
                const frame = document.querySelector('#readme iframe')
                const body = frame.contentDocument.body
                return frame.clientHeight > 900 && Math.abs(frame.clientHeight - body.getBoundingClientRect().height) <= 2
            }""",
                timeout=4000,
            )
            assert reader.locator("html").evaluate("el => el.scrollHeight <= el.clientHeight + 1")

        # Opening a portable export from disk gives its preview an opaque
        # origin. Neither the outer viewer nor the README should scroll inside.
        page.goto((destination / snapshot.static_archive_path / "index.html").as_uri())
        viewer = page.locator("#main-frame")
        expect(viewer).to_have_attribute("data-size-mode", "content")
        offline_reader = viewer.content_frame.locator("#readme iframe")
        expect(offline_reader.content_frame.locator("body")).to_contain_text("ArchiveBox")
        expect(viewer.content_frame.get_by_role("link", name="Download ZIP")).to_have_text("ZIP")
        expect(offline_reader).to_be_visible()
        page.wait_for_function("document.querySelector('#main-frame').clientHeight > 900", timeout=4000)
        assert require(offline_reader.bounding_box())["height"] > 900
        assert require(viewer.bounding_box())["height"] > require(offline_reader.bounding_box())["height"]
        exported = destination / snapshot.static_archive_path
        assert (exported / "git/common.sh").read_bytes() == script.read_bytes()
        page.goto((exported / "git/index.html").as_uri())
        expect(page.locator("body > header")).to_have_count(0)
        with page.expect_download() as folder:
            page.locator(".toolbar #download-zip").click()
        assert folder.value.suggested_filename == "git.zip"
        with zipfile.ZipFile(folder.value.path()) as archive:
            assert archive.read("git/common.sh") == script.read_bytes()
            assert "git/index.html" not in archive.namelist()
        page.get_by_role("link", name="README.md", exact=True).click()
        source_viewer = page.frame_locator("#content iframe")
        expect(source_viewer.locator("pre.archivebox-text-preview")).to_have_text(readme.read_text())
        page.get_by_role("button", name="Preview", exact=True).click()
        expect(source_viewer.frame_locator(".document-preview").locator("body")).to_contain_text("ArchiveBox")
        page.get_by_role("button", name="Source", exact=True).click()
        expect(source_viewer.locator("pre.archivebox-text-preview")).to_be_visible()
        page.get_by_role("link", name="common.sh", exact=True).click()
        expect(page).to_have_title("common.sh")
        expect(page.locator(".archivebox-text-preview .syntax-comment").first).to_have_text("#!/usr/bin/env bash")
        assert page.locator("pre").text_content() == script.read_text()
        browser.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_document_modes_share_urls_and_keep_text_plain(snapshot, live_server, browser_runtime, theme):
    import re
    from pathlib import Path

    from archivebox.core.routes_util import get_snapshot_host
    from archivebox.machine.models import Machine

    port = urlsplit(live_server.url).port
    machine = Machine.current()
    machine.config = {**machine.config, "BASE_URL": f"http://archivebox.localhost:{port}", "UI_THEME": theme}
    machine.save(update_fields=["config"])
    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    folder = snapshot.output_dir / "staticfile"
    folder.mkdir(parents=True)
    files = {
        "notes & links.md": "# ArchiveBox\n\nA **saved** article.\n\n![Card](../images/social%20card.png)",
        "article.html": '<h1>ArchiveBox</h1><script>document.querySelector("h1").remove()</script>',
        "summary.TXT": '# Title\n{"count": 123}',
    }
    with zipfile.ZipFile(folder / "docs.zip", "w", zipfile.ZIP_DEFLATED) as archive:
        archive.write(Path(__file__).parents[2] / "publicsite/assets/social-card.png", "images/social card.png")
        for name, text in files.items():
            (folder / name).write_text(text)
            archive.write(folder / name, "docs/" + name)
    host = get_snapshot_host(str(snapshot.id)).split(":")[0]
    base = f"http://{host}:{port}/staticfile/"

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=[*browser_runtime["chrome_args"], f"--host-resolver-rules=MAP {host} 127.0.0.1"],
        )
        page = browser.new_page(color_scheme="light" if theme == "dark" else "dark")
        page.set_default_timeout(5000)
        for kind in ("file", "directory", "zip"):
            for name, text in files.items():
                if kind == "file":
                    page.goto(base + name + "?preview=1&raw=1")
                else:
                    page.goto(base + ("?files=1" if kind == "directory" else "docs.zip?preview=1"))
                    if kind == "zip":
                        page.get_by_role("button", name="docs/", exact=True).click()
                    page.locator(".entry-name").and_(page.get_by_text(name, exact=True)).click()
                viewer = page.frame_locator("#content iframe") if kind == "directory" else page
                source = viewer.locator("#content pre" if kind == "zip" else ".archivebox-text-preview")
                expect(source).to_have_text(text)
                preview = page.get_by_role("button", name="Preview", exact=True)
                if name.endswith(".TXT"):
                    expect(preview).to_have_count(0)
                    expect(source.locator("span")).to_have_count(0)
                    expect(source).to_have_css("color", "rgb(0, 0, 0)" if theme == "light" else "rgb(244, 240, 230)")
                    expect(source).to_have_css("background-color", "rgb(255, 255, 255)" if theme == "light" else "rgb(30, 30, 30)")
                    continue
                expect(source.locator("span").first).to_be_visible()
                preview.click()
                rendered = viewer.frame_locator("iframe.document-preview")
                expect(rendered.locator("h1")).to_have_text("ArchiveBox")
                if name.endswith(".md"):
                    expect(rendered.locator("strong")).to_have_text("saved")
                    expect(rendered.locator("body")).to_have_css(
                        "background-color",
                        "rgb(255, 255, 255)" if theme == "light" else "rgb(30, 30, 30)",
                    )
                    if kind == "zip":
                        picture = rendered.get_by_role("img", name="Card")
                        expect(picture).to_have_attribute("src", re.compile("^data:image/png"))
                        assert picture.evaluate("async img => { await img.decode(); return img.naturalWidth; }") > 0
                if kind != "file":
                    # Expanding a preview must keep the existing frame and its scroll position.
                    frame = rendered.locator("h1").element_handle()
                    page.get_by_role("button", name="Full preview", exact=True).click()
                    expect(page.locator(".listing")).to_be_hidden()
                    assert "layout=preview" in page.url
                    page.get_by_role("button", name="Split view").click()
                    expect(page.locator(".listing")).to_be_visible()
                    assert frame.evaluate("heading => heading.isConnected")
                    page.get_by_role("button", name="Full preview", exact=True).click()
                assert "view=preview" in page.url
                page.reload()
                expect(rendered.locator("h1")).to_have_text("ArchiveBox")
                with page.expect_download() as download:
                    page.get_by_role("link" if kind == "file" else "button", name="Download", exact=True).click()
                assert download.value.path().read_bytes() == text.encode()
                page.get_by_role("button", name="Source", exact=True).click()
                expect(source).to_have_text(text)
                assert source.text_content() == text
                assert "view=source" in page.url
        browser.close()
