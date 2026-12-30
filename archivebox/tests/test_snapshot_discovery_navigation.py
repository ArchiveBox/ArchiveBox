# ci-runner: hosted
# ci-workers: 1
# captured_page runs every plugin and caches the browser capture per process.
"""Discovered saved files remain usable when moving between output stacks."""

import shutil
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from archivebox.core.models import ArchiveResult
from archivebox.tests.conftest import captured_page, set_machine_config


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("target", ["card", "browse_link"])
def test_discovered_cards_and_browse_all_files(snapshot, live_server, browser_runtime, target):
    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    page_file = captured_page()
    for plugin in ("title", "git"):
        root = snapshot.output_dir / plugin
        root.mkdir(parents=True)
        shutil.copyfile(page_file, root / "content.html")
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="title",
        status=ArchiveResult.StatusChoices.SUCCEEDED,
        output_str="content.html",
        output_files={"content.html": {"size": page_file.stat().st_size, "mimetype": "text/html"}},
    )
    # Legacy successful results can lack the file map populated by newer hooks.
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="git",
        status=ArchiveResult.StatusChoices.SUCCEEDED,
        output_str="",
        output_size=page_file.stat().st_size,
    )
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=["--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
        )
        try:
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            shell = f"http://web.archivebox.localhost:{port}{snapshot.get_absolute_url()}/index.html"
            page.goto(shell, wait_until="domcontentloaded")
            # Discovery runs from Other files, but Git belongs in Embedded media.
            other = page.locator(".output-stack-other")
            other.click()
            expect(page.locator("#stack-tray .discovery-status")).to_have_text("")
            discovered = page.locator('#stack-tray .thumb-card[data-plugin-name="git"]')
            expect(discovered).to_have_count(0)
            media = page.locator(".output-stack-embedded_media")
            media.click()
            expect(discovered).to_be_visible()
            page.get_by_role("button", name="Collapse stack", exact=True).click()
            expect(discovered).not_to_be_visible()
            media.click()
            expect(discovered).to_be_visible()
            other.click()
            files_card = page.locator("#stack-tray [data-other-files]")
            files = page.frame_locator("#main-frame")
            expect(files.get_by_role("heading", name="/", level=1, exact=True)).to_be_visible()
            files.get_by_role("link", name="git/", exact=True).click()
            expect(files.get_by_role("heading", name="git/", level=1, exact=True)).to_be_visible()
            expect(files.get_by_role("link", name="content.html", exact=True)).to_be_visible()
            if target == "card":
                bounds = files_card.bounding_box()
                assert bounds is not None
                files_card.click(position={"x": bounds["width"] - 8, "y": bounds["height"] - 8})
            else:
                files_card.get_by_role("link", name="📁 Browse all files", exact=True).click()
            expect(files.get_by_role("heading", name="/", level=1, exact=True)).to_be_visible()
            expect(page.locator(".output-stack-other")).to_have_attribute("aria-expanded", "true")
            expect(files_card).to_have_class("thumb-card selected-card")
            assert len(page.context.pages) == 1
            assert not errors
        finally:
            browser.close()
