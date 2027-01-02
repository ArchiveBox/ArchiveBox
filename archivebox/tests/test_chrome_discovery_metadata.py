"""Native browser keeps discovered Chrome output in its Metadata stack."""

from archivebox.tests.conftest import set_machine_config
from urllib.parse import urlsplit
import pytest


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("declared", [False, True])
@pytest.mark.parametrize("status", ["sealed", "started"])
def test_chrome_discovery_metadata(snapshot, live_server, browser_runtime, tmp_path, declared, status):
    from playwright.sync_api import sync_playwright, expect
    from archivebox.core.models import ArchiveResult

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    snapshot.permissions = "public"
    snapshot.status = status
    snapshot.save(update_fields=["permissions", "status"])
    folder = snapshot.output_dir / "chrome"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "frame_loads.json").write_text('{"frames": []}')
    (snapshot.output_dir / "notes.txt").write_text("Local notes")
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="chrome",
        hook_name="on_Snapshot__02_chrome_navigate",
        status="succeeded",
        output_str="chrome/navigation.json" if declared else "",
        output_files={"navigation.json": {"size": 20, "mimetype": "application/json"}} if declared else {},
        output_size=20,
    )
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page()
        discoveries = []
        page.on("request", lambda request: discoveries.append(request.url) if "discover_outputs=1" in request.url else None)
        url = f"http://web.archivebox.localhost:{port}{snapshot.get_absolute_url()}"
        deferred = status == "sealed" and declared
        if deferred:
            page.goto(url)
            expect(page.locator(".output-stack-other")).to_be_visible()
            assert not discoveries, discoveries
        else:
            with page.expect_response(lambda response: "discover_outputs=1" in response.url) as discovery:
                page.goto(url)
            assert discovery.value.status == 200
            expect(page.locator(".thumb-card[data-discover-files] .discovery-status")).to_have_text("")

        # Installed plugins can add derived Metadata cards alongside discovered files.
        def stack_name(group, label, count):
            size = page.locator(f".output-stack-{group} .stack-size").text_content()
            return ", ".join(filter(None, [label, size, "1 output" if count == 1 else f"{count} outputs"]))

        count = int(page.locator(".output-stack-metadata .stack-count").inner_text())
        assert count > 0
        metadata = page.get_by_role("button", name=stack_name("metadata", "Metadata", count), exact=True)
        expect(metadata).to_be_visible()
        tray = page.locator(".stack-tray")
        chrome_selector = '.thumb-card[data-plugin-name="chrome" i]'
        if deferred:
            # Files added after sealing stay discoverable when Files is opened.
            (snapshot.output_dir / "later-note.txt").write_text("A later local note")
            with page.expect_response(lambda response: "discover_outputs=1" in response.url) as discovery:
                page.get_by_role("button", name=stack_name("other", "Other files", 1), exact=True).click()
            assert discovery.value.status == 200
            expect(page.locator("#stack-tray .loose-items").get_by_text("later-note.txt", exact=False)).to_be_visible()
            page.screenshot(path=str(tmp_path / "discovered-files.png"))
        else:
            page.get_by_role("button", name=stack_name("other", "Other files", 1), exact=True).click()
        expect(tray).to_be_visible()
        expect(tray.locator(chrome_selector)).to_have_count(0)

        metadata.click()
        chrome = tray.locator(f'{chrome_selector}[data-output-group="metadata"]')
        expect(chrome).to_have_count(1)
        expect(chrome).to_be_visible()
        cards = tray.locator('.thumb-card[data-output-group="metadata"]')
        expect(metadata).to_have_accessible_name(stack_name("metadata", "Metadata", cards.count()))

        if deferred:
            # An explicit shared hash for an undeclared file still performs
            # discovery without requiring a visit to the Other files stack.
            shared = browser.new_page()
            with shared.expect_response(lambda response: "discover_outputs=1" in response.url) as discovery:
                shared.goto(url + "#later-note.txt")
            assert discovery.value.status == 200
            expect(shared.frame_locator("#main-frame").locator("body")).to_contain_text("A later local note")
        browser.close()
