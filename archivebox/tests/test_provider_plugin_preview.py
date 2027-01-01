# ci-runner: hosted
# ci-workers: 1
# Chrome hits the shared host memory reserve even with one document capture at a time.
"""Capture real public provider documents with the CLI, then open them in the UI.

These network acceptance tests deliberately fail when a public fixture changes
or its owner revokes access. Plugin-local tests assert provider-specific content.
"""

from archivebox.tests import require
from typing import Any
import hashlib
import json
import zipfile
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit

import pytest
from abx_plugins import get_plugins_dir
from playwright.sync_api import Error as PlaywrightError, expect, sync_playwright

from archivebox.config.common import is_sensitive_config_key
from archivebox.misc.monkey_patches import SENSITIVE_QUERY_PARAM_RE

from .conftest import cli_env, get_free_port, public_document_denylist, run_archivebox_cmd, start_archivebox_server, stop_archivebox_process


DOCUMENT_PROVIDERS = {"microsoft365", "notion", "figma", "tldraw", "excalidraw", "drawio", "miro", "canva", "protondocs", "iwork"}


# CI schedules files independently. Balance measured capture times across
# the three files so each hosted runner still needs only one browser at once.
@pytest.mark.parametrize("plugin", ["nextcloud", "protondocs", "onedrive", "iclouddrive"])
def test_public_provider_capture_and_preview(plugin, initialized_archive, browser_runtime):
    capture_and_preview(plugin, initialized_archive, browser_runtime)


def check_pdf_viewer(viewer, embedded):
    # A filename and download link cannot replace the native page and zoom controls.
    expect(viewer.locator("viewer-toolbar")).to_be_visible()
    expect(viewer.get_by_role("textbox", name="Page number", exact=True)).to_have_value("1")
    if embedded:
        expect(viewer.locator('embed[type="application/x-google-chrome-pdf"]')).to_be_visible()
    else:
        expect(viewer.get_by_role("tab", name="Thumbnail for page 1", exact=True)).to_be_visible()


def check_document_browser(page, preview, manifest):
    """Exercise the native file browser when the installed plugin opens it."""
    # The locked plugin wheel can predate the file browser. Wait for the
    # first actual format, not the empty toolbar before a redirect.
    expect(preview.locator("#layouts, #formats button.format").first).to_be_visible()
    if not preview.locator("#layouts").count():
        return False
    pdf = next(item for item in manifest["files"] if item["format"] == "pdf")
    expect(preview.locator("body")).to_have_attribute("data-layout", "preview")
    expect(preview.locator("#filename")).to_contain_text(pdf["filename"])
    expect(preview.locator("#content iframe")).to_be_visible()
    expect(preview.locator("#formats, #preview-title")).to_have_count(0)
    preview.get_by_role("button", name="Enter fullscreen").click()
    expect(page.locator("#main-frame:fullscreen")).to_be_visible()
    expect(preview.locator("html:fullscreen")).to_be_visible()

    def is_pdf(frame):
        return frame.url == "chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai/index.html"

    viewer = next(filter(is_pdf, page.frames), None) or page.wait_for_event("framenavigated", predicate=is_pdf)
    check_pdf_viewer(viewer, embedded=True)
    preview.get_by_role("button", name="Exit fullscreen").click()
    expect(page.locator(":fullscreen")).to_have_count(0)
    expect(preview.locator("#filename")).to_contain_text(pdf["filename"])
    preview.get_by_role("button", name="Split view", exact=True).click()
    expect(preview.locator("body")).to_have_attribute("data-layout", "split")
    for item in manifest["files"]:
        expect(preview.locator(".entry-name").filter(has_text=item["filename"])).to_be_visible()
    return True


def capture_and_preview(plugin, root, browser_runtime, *, headless=True):
    """Exercise the CLI and browser UI for public and authenticated providers."""
    plugin_dir = Path(get_plugins_dir()) / plugin
    recipe = json.loads((plugin_dir / "screenshot.json").read_text())
    port = get_free_port()
    env = cli_env(
        ABXPKG_LIB_DIR=str(browser_runtime["lib_dir"]),
        CHROME_BINARY=str(browser_runtime["chrome_binary"]),
        CHROME_HEADLESS=str(headless),
        BASE_URL=f"http://archivebox.localhost:{port}",
        BIND_ADDR=f"127.0.0.1:{port}",
    )
    captured = run_archivebox_cmd(
        ["add", f"--plugins={plugin},title", "--url-denylist", public_document_denylist(recipe["url"]), recipe["url"]],
        cwd=root,
        env={**env, "ARCHIVEBOX_PROVIDER_CAPTURE_TRACE": "1"},
        timeout=240,
    )
    (root / "capture.log").write_text(captured.stdout + captured.stderr)
    assert captured.returncode == 0, captured.stdout + captured.stderr
    listed = run_archivebox_cmd(["list", "--json"], cwd=root, env=env, timeout=30)
    assert listed.returncode == 0, listed.stderr
    snapshots, _ = json.JSONDecoder().raw_decode(listed.stdout.lstrip())
    assert len(snapshots) == 1
    snapshot = snapshots[0]
    output = Path(snapshot["output_dir"]) / plugin
    manifest_path = output / "downloads.json"
    if not manifest_path.is_file():
        # Only the authenticated hook's explicit login result distinguishes
        # a lost session from a broken export or a changed public fixture.
        if not headless:
            reason = f"Persona must be logged in to {plugin}.com"
            for line in (captured.stdout + "\n" + captured.stderr).splitlines():
                fields = line.split()
                if fields[:2] == [f"on_Snapshot__53_{plugin}", "noresults"] and line.rstrip().endswith(reason):
                    raise PermissionError(reason)
        # The CLI summary omits hook stderr and CI removes authenticated test
        # collections. Keep bounded failure diagnostics before that cleanup so
        # a timeout identifies its actual export phase without retaining profiles.
        diagnostics = []
        for log in sorted(output.glob("*.stderr.log"))[-4:]:
            with log.open("rb") as stream:
                stream.seek(max(0, log.stat().st_size - 16_384))
                diagnostics.append(f"{log.name}:\n{stream.read().decode(errors='replace')}")
        message = f"{plugin} did not produce {manifest_path}\n{captured.stdout}{captured.stderr}\n" + "\n".join(diagnostics)
        message = SENSITIVE_QUERY_PARAM_RE.sub(r"\1[REDACTED]", message)
        secrets = [value for key, value in env.items() if value and is_sensitive_config_key(key)]
        if auth_file := env.get("AUTH_STORAGE_FILE"):
            # Browser errors may contain session material; redact the actual
            # supplied cookie/storage values as well as named config secrets.
            auth = json.loads(Path(auth_file).read_text())
            secrets.extend(cookie.get("value", "") for cookie in auth.get("cookies", []))
            secrets.extend(item.get("value", "") for origin in auth.get("origins", []) for item in origin.get("localStorage", []))
        for secret in sorted({str(value) for value in secrets if value}, key=len, reverse=True):
            message = message.replace(secret, "[REDACTED]")
        pytest.fail(message)
    manifest = json.loads(manifest_path.read_text())
    assert manifest["files"], captured.stdout
    for item in manifest["files"]:
        data = (output / item["path"]).read_bytes()
        assert len(data) == item["size"] > 0
        assert hashlib.sha256(data).hexdigest() == item["sha256"]

    server = start_archivebox_server(root, port=port, env=env, log_name="server.log")
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
            page = browser.new_page(viewport={"width": 1600, "height": 1000}, accept_downloads=True)
            preview_events: list[dict[str, Any]] = []
            if plugin == "notion":
                # This public fixture intermittently reaches an empty viewer in
                # CI. Retain browser evidence without recording network bodies
                # or authenticated provider sessions.
                page.on("pageerror", lambda error: preview_events.append({"error": str(error)}))
                page.on("console", lambda message: preview_events.append({"console": message.type, "text": message.text}))
                page.on("framenavigated", lambda frame: preview_events.append({"frame": frame.name, "url": frame.url}))
                page.on("requestfailed", lambda request: preview_events.append({"request": request.url, "failure": request.failure}))
            page.goto(f"http://web.archivebox.localhost:{port}/public/")
            # Discover and follow the real snapshot link rendered by the index.
            snapshot_link = page.locator(f'a[href*="/web/"][href*="{snapshot["id"]}"]').first
            snapshot_link.click()
            stack = page.get_by_role("button", name="Embedded media,", exact=False)
            transitions = None
            if plugin == "notion":
                # The provider viewer can be the default when it is the only
                # capture. Start from the sandboxed Files view to exercise
                # the boundary crossing regardless of output ordering.
                page.goto(f"{page.url}#all")
                expect(page.frame_locator("#main-frame").get_by_role("searchbox", name="Filter files")).to_be_visible()
                assert page.locator("#main-frame").get_attribute("sandbox") is not None
                transitions = page.evaluate_handle("""() => {
                    const frames = [];
                    const observer = new MutationObserver(records => {
                        for (const record of records)
                            for (const node of record.addedNodes)
                                if (node.id === 'main-frame') frames.push(node);
                    });
                    observer.observe(document.getElementById('main-frame-wrapper'), {childList: true});
                    return {frames, observer};
                }""")
            stack.click()
            card = page.locator(f'.thumb-card[data-plugin-name="{plugin}"]')
            if transitions is not None:
                # Crossing from the sandboxed Files view to a trusted viewer must
                # replace the frame once and navigate that connected frame.
                # A reentrant history event must not replace it mid-selection.
                selected_frames = transitions.evaluate("""({frames, observer}) => {
                    observer.disconnect();
                    return frames.map(frame => ({connected: frame.isConnected, src: frame.src, sandbox: frame.getAttribute('sandbox')}));
                }""")
                transitions.dispose()
                revision = card.get_attribute("data-output-revision")
                assert revision
                raw_preview = card.get_attribute("data-preview-url")
                assert raw_preview
                preview_url = urlsplit(raw_preview)
                assert dict(parse_qsl(preview_url.query))["_abx_rev"].startswith(f"{revision}-")
                assert selected_frames == [{"connected": True, "src": raw_preview, "sandbox": None}]
            card.locator('a[target="preview"]').first.click()
            preview = page.frame_locator("#main-frame")
            browser_pdf = (
                plugin in DOCUMENT_PROVIDERS
                and any(item["format"] == "pdf" for item in manifest["files"])
                and check_document_browser(page, preview, manifest)
            )
            if browser_pdf:
                for item in manifest["files"]:
                    with page.expect_download() as original:
                        preview.locator(".directory-entry").filter(has_text=item["filename"]).locator(".entry-download").click()
                    assert original.value.failure() is None
                    assert Path(original.value.path()).read_bytes() == (output / item["path"]).read_bytes()
                preview.get_by_role("button", name="Full preview", exact=True).click()
                expect(preview.locator("body")).to_have_attribute("data-layout", "preview")
                preview.get_by_role("button", name="Split view", exact=True).click()
            elif plugin in DOCUMENT_PROVIDERS:
                formats = preview.locator("#formats button.format")
                try:
                    expect(formats).to_have_count(len(manifest["files"]))
                except AssertionError:
                    if plugin == "notion":
                        preview_events.append(
                            {"browser": browser.version, "frames": [{"name": frame.name, "url": frame.url} for frame in page.frames]},
                        )
                        (root / "snapshot-browser.log").write_text(json.dumps(preview_events, indent=2))
                        # Archived card viewers can have nested frames named
                        # preview too; retain the frame used by this assertion.
                        element = page.locator("#main-frame").element_handle()
                        frame = element.content_frame() if element else None
                        if frame:
                            try:
                                viewer_html = frame.content()
                            except PlaywrightError as error:
                                viewer_html = f"Unable to read preview frame: {error}"
                            (root / "snapshot-viewer.log").write_text(viewer_html)
                    raise
                for item in manifest["files"]:
                    button = preview.get_by_role("button", name=item["format"].upper(), exact=True)
                    button.click()
                    expect(button).to_have_attribute("aria-pressed", "true")
                    expect(preview.locator("#preview-title")).to_have_text(item["filename"])
                    # Each format button must expose its actual original file.
                    with page.expect_download() as original:
                        preview.locator("#download").click()
                    assert original.value.failure() is None
                    assert Path(original.value.path()).read_bytes() == (output / item["path"]).read_bytes()
                preview.get_by_role("link", name="View all files", exact=True).click()
                expect(preview.get_by_role("searchbox", name="Filter files")).to_be_visible()
                # The manifest URL stays in iframe.src after the viewer's own
                # navigation. Clicking its card must still reopen the toolbar.
                card.locator('a[target="preview"]').first.click()
                expect(formats).to_have_count(len(manifest["files"]))
                preview.get_by_role("link", name="View all files", exact=True).click()
            expect(preview.get_by_role("searchbox", name="Filter files")).to_be_visible()

            # Browse actual downloaded folders, then download an original again
            # through the viewer and compare its bytes with the capture.
            selected = min(
                manifest["files"],
                key=lambda item: (item["format"] not in {"png", "svg", "jpeg", "jpg"}, item["format"] not in {"md", "txt"}, item["size"]),
            )
            if plugin == "notion":
                # Keep Markdown as an original download; its accompanying HTML
                # preserves tables in the standard viewer's document view.
                selected = next(item for item in manifest["files"] if item["format"] == "html")
            relative = Path(selected["path"]).relative_to("files")
            for directory in relative.parts[:-1]:
                preview.get_by_role("link", name=directory + "/", exact=True).click()
            expect(preview.locator(".entry-name").filter(has_text=relative.name)).to_be_visible()
            with page.expect_download() as downloaded:
                preview.locator(".directory-entry").filter(has_text=relative.name).locator(".entry-download").click()
            assert downloaded.value.failure() is None
            assert Path(downloaded.value.path()).read_bytes() == (output / selected["path"]).read_bytes()

            if selected["format"] in {"png", "svg", "jpeg", "jpg"}:
                # Large originals intentionally have no directory thumbnail.
                # Open the real saved image through its normal file link.
                with page.expect_event(
                    "framenavigated",
                    predicate=lambda frame: unquote(urlsplit(frame.url).path).endswith("/" + relative.as_posix()),
                ) as navigated:
                    preview.locator(".directory-link").filter(has_text=relative.name).click()
                navigated.value.wait_for_load_state("load")
                rendered = preview.frame_locator("#content iframe").locator(".archivebox-image-preview img")
                expect(rendered).to_be_visible()
                assert rendered.evaluate(
                    "el => el.tagName.toLowerCase() === 'svg' ? el.getBoundingClientRect().width > 0 : el.complete && el.naturalWidth > 0",
                )
                assert require(rendered.bounding_box())["width"] <= require(page.locator("#main-frame").bounding_box())["width"]
            elif selected["format"] in {"md", "txt"} and selected["size"] < 65536:
                expect(preview.locator("pre").filter(has_text=(output / selected["path"]).read_text().strip()[:60])).to_be_visible()
                if selected["format"] == "md":
                    preview.locator(".directory-link").filter(has_text=relative.name).click()
                    expect(preview.frame_locator("#content iframe").locator("body")).to_contain_text(manifest["title"])
            elif selected["format"] == "html":
                preview.locator(".directory-link").filter(has_text=relative.name).click()
                source = preview.frame_locator("#content iframe").locator("pre.archivebox-text-preview")
                expect(source).to_be_visible()
                assert source.text_content() == (output / selected["path"]).read_text()
                # The file previewer shows source. The document card renders the
                # actual saved page, including its tables and page title.
                card.locator('a[target="preview"]').first.click()
                document = preview.frame_locator("#preview")
                expect(document.get_by_role("table")).to_have_count(4)
                expect(document.locator("body")).to_contain_text(manifest["title"])
            elif selected["format"] == "zip":
                with zipfile.ZipFile(output / selected["path"]) as archive:
                    assert archive.testzip() is None
                    picture = min(
                        (item for item in archive.infolist() if Path(item.filename).suffix.lower() in {".jpg", ".jpeg", ".png"}),
                        key=lambda item: item.file_size,
                    )
                    expected_image = archive.read(picture)
                preview.locator(".directory-link").filter(has_text=relative.name).click()
                for directory in Path(picture.filename).parts[:-1]:
                    preview.locator("button.entry").filter(has_text=directory + "/").click()
                preview.locator("button.entry").filter(has_text=Path(picture.filename).name).click()
                saved_image = preview.locator("#content img")
                expect(saved_image).to_be_visible()
                assert saved_image.evaluate("el => el.complete && el.naturalWidth > 0")
                with page.expect_download() as zip_download:
                    preview.get_by_role("button", name="Download", exact=True).click()
                assert zip_download.value.failure() is None
                assert Path(zip_download.value.path()).read_bytes() == expected_image
            elif selected["format"] == "pdf":
                with (
                    page.expect_response(
                        lambda response: (
                            unquote(urlsplit(response.url).path).endswith("/" + relative.as_posix())
                            and response.headers.get("content-type", "").startswith("application/pdf")
                        ),
                    ) as pdf_response,
                    page.expect_event(
                        "framenavigated",
                        predicate=lambda frame: frame.url == "chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai/index.html",
                    ) as pdf_viewer,
                ):
                    preview.locator(".directory-link").filter(has_text=relative.name).click()
                assert pdf_response.value.status == 200
                # Chrome renders PDFs in its built-in extension's child frame.
                # Verify the actual viewer and a loaded page thumbnail.
                viewer = pdf_viewer.value
                check_pdf_viewer(viewer, embedded=browser_pdf)
                # Chrome displays an embedded PDF /Title when one is present.
                pdf_title = {
                    "box": "Microsoft Word - registration.docx",
                    "microsoft365": "The Child Welfare Research-to-Policy Network",
                    "iwork": "CoT-zuzalu-final",
                    "canva": 'Copy of Public Access - Certificate v1 (Bleed) - 8.5 x 11"',
                    "figma": "Style Guide Starter (Copy) (Copy)",
                }.get(plugin, relative.name)
                if browser_pdf:
                    # The extension creates the embed before it reads /Title.
                    expect(viewer.locator("head > title")).to_have_js_property("textContent", pdf_title)
                else:
                    expect(viewer.locator("viewer-toolbar")).to_contain_text(pdf_title)

            if plugin in DOCUMENT_PROVIDERS:
                # A bookmarked raw manifest must retain the snapshot sandbox,
                # even though this same path also has a trusted full card.
                shell = page.url.split("#", 1)[0]
                page.goto(f"{shell}#{plugin}/downloads.json?preview=1&raw=1")
                expect(preview.locator("pre")).to_be_visible()
                assert json.loads(preview.locator("pre").inner_text()) == manifest
                assert page.locator("#main-frame").get_attribute("sandbox") is not None
                pdf = next((item for item in manifest["files"] if item["format"] == "pdf"), None)
                if pdf:
                    with page.expect_event(
                        "framenavigated",
                        predicate=lambda frame: frame.url == "chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai/index.html",
                    ) as best_viewer:
                        card.locator('a[target="preview"]').first.click()
                    check_pdf_viewer(best_viewer.value, embedded=browser_pdf)
                    # Gallery URLs and bookmarked snapshots must also load the
                    # native PDF when entering the document viewer directly.
                    assert page.locator("#main-frame").get_attribute("sandbox") is None
                    with page.expect_event(
                        "framenavigated",
                        predicate=lambda frame: frame.url == "chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai/index.html",
                    ) as reloaded_viewer:
                        page.reload()
                    check_pdf_viewer(reloaded_viewer.value, embedded=browser_pdf)
                else:
                    card.locator('a[target="preview"]').first.click()
                    saved_preview = preview.frame_locator("#preview")
                    if plugin == "notion":
                        expect(saved_preview.get_by_role("table")).to_have_count(4)
                    elif plugin in {"tldraw", "excalidraw", "drawio"}:
                        expect(saved_preview.locator("img, svg").first).to_be_visible()
                    else:
                        expect(saved_preview.locator("body")).to_contain_text("artists")
                if browser_pdf:
                    expect(preview.locator('button[data-layout="preview"]')).to_have_attribute("aria-pressed", "true")
                else:
                    expect(preview.locator('#formats button[aria-pressed="true"]')).to_have_count(1)
            page.get_by_role("button", name="Toggle saved outputs", exact=True).click()
            page.locator("body").press("Control+Home")
            expect(page.get_by_role("banner")).to_be_visible()
            for label, width, height in (("desktop", 1600, 1000), ("tablet", 1024, 1366), ("mobile", 390, 844)):
                page.set_viewport_size({"width": width, "height": height})
                page.screenshot(path=str(root / f"{plugin}-{label}.jpg"), type="jpeg", quality=85)
            browser.close()
    finally:
        stop_archivebox_process(server)
    return manifest
