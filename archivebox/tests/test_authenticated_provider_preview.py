# ci-environment: provider-capture
"""Explicit live snapshot acceptance requiring an authorized browser persona.

Run this file by path with AUTH_STORAGE_FILE set to the existing persona's
storage-state JSON. These tests capture real public documents through the CLI;
the providers require an authenticated browser for their native export menus.
"""

import hashlib
import os
import zipfile
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from .conftest import cli_env, run_archivebox_cmd
from .test_provider_plugin_preview import capture_and_preview, check_document_browser, check_pdf_viewer


@pytest.mark.parametrize("plugin", ["figma", "miro", "canva"])
def test_authenticated_public_provider_capture_and_preview(plugin, initialized_archive, browser_runtime):
    auth = os.environ.get("AUTH_STORAGE_FILE")
    assert auth and Path(auth).is_file(), "Set AUTH_STORAGE_FILE to an authorized provider persona"
    # Match the signed-in interactive browser used by these provider export
    # flows. Figma and Canva reject headless Chromium even with valid cookies.
    manifest = capture_and_preview(plugin, initialized_archive, browser_runtime, headless=False)

    # Use the same capture after the ArchiveBox server stops. A local file must
    # work without the provider session, a warm browser cache or a network.
    destination = initialized_archive / "export"
    exported = run_archivebox_cmd(
        ["manage", "site_export", "--query", "", "--format", "html_zip", "--destination", str(destination)],
        input="y\n",
        cwd=initialized_archive,
        env=cli_env(ABXPKG_LIB_DIR=str(browser_runtime["lib_dir"])),
    )
    assert exported.returncode == 0, exported.stderr
    site = initialized_archive / "offline"
    with zipfile.ZipFile(destination / "site.zip") as archive:
        archive.extractall(site)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(offline=True, service_workers="block")
        page.goto((site / "index.html").as_uri())
        page.locator("a.snapshot-title").click()
        card = page.locator(f'.stack-tray .thumb-card[data-plugin-name="{plugin}"]')
        if not card.is_visible():
            page.get_by_role("button", name="Embedded media,", exact=False).click()
        card.locator('a[target="preview"] h2').first.click()
        preview = page.frame_locator("#main-frame")
        browser_pdf = check_document_browser(page, preview, manifest)
        if browser_pdf:
            for item in manifest["files"]:
                link = preview.locator(".directory-entry").filter(has_text=item["filename"]).locator(".entry-download")
                target = urlsplit(link.evaluate("link => link.href"))
                assert target.scheme == "file"
                original = Path(unquote(target.path)).resolve()
                assert original.is_relative_to(site.resolve())
                assert hashlib.sha256(original.read_bytes()).hexdigest() == item["sha256"]
            preview.get_by_role("button", name="Full preview", exact=True).click()
        else:
            expect(preview.locator("#formats button.format")).to_have_count(len(manifest["files"]))
            for item in manifest["files"]:
                button = preview.get_by_role("button", name=item["format"].upper(), exact=True)
                button.click()
                expect(button).to_have_attribute("aria-pressed", "true")
                expect(preview.locator("#preview-title")).to_have_text(item["filename"])
                target = urlsplit(preview.locator("#download").evaluate("link => link.href"))
                assert target.scheme == "file"
                original = Path(unquote(target.path)).resolve()
                assert original.is_relative_to(site.resolve())
                assert hashlib.sha256(original.read_bytes()).hexdigest() == item["sha256"]
                if item["format"] == "pdf":
                    expect(preview.locator("#preview")).to_have_attribute(
                        "src",
                        target._replace(query="", fragment="view=FitH").geturl(),  # codespell:ignore fith
                    )
        # Reopen the selected card from its bookmark. The initial document
        # may already be rendering when the user selects the same card.
        with page.expect_event(
            "framenavigated",
            predicate=lambda frame: frame.url == "chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai/index.html",
        ) as pdf:
            page.reload()
        check_pdf_viewer(pdf.value, embedded=browser_pdf)
        browser.close()
