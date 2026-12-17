"""Native browser keeps discovered Chrome output in its Metadata stack."""

from urllib.parse import urlsplit
import pytest


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("declared", [False, True])
@pytest.mark.parametrize("status", ["sealed", "started"])
def test_chrome_discovery_metadata(snapshot, live_server, browser_runtime, tmp_path, declared, status):
    from playwright.sync_api import sync_playwright, expect
    from archivebox.core.models import ArchiveResult
    from archivebox.machine.models import Machine

    port = urlsplit(live_server.url).port
    machine = Machine.current()
    machine.config = {**machine.config, "BASE_URL": f"http://archivebox.localhost:{port}"}
    machine.save(update_fields=["config"])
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
            expect(page.locator("[data-other-files]")).to_be_visible()
            assert not discoveries, discoveries
        else:
            with page.expect_response(lambda response: "discover_outputs=1" in response.url) as discovery:
                page.goto(url)
            assert discovery.value.status == 200
            expect(page.locator(".thumb-card[data-discover-files] .discovery-status")).to_have_text("")
        # Installed plugins can add derived Metadata cards alongside discovered files.
        tray = page.locator(".thumb-grid")
        expect(tray).to_be_visible()
        chrome_selector = '.thumb-card[data-plugin-name="chrome" i]'
        if deferred:
            # Files added after sealing stay discoverable when Files is opened.
            (snapshot.output_dir / "later-note.txt").write_text("A later local note")
            with page.expect_response(lambda response: "discover_outputs=1" in response.url) as discovery:
                page.locator("[data-other-files] .thumb-body a[target=preview]").click()
            assert discovery.value.status == 200
            expect(page.locator(".thumb-grid .loose-items").get_by_text("later-note.txt", exact=False)).to_be_visible()
            page.screenshot(path=str(tmp_path / "discovered-files.png"))
        else:
            page.locator("[data-other-files] .thumb-body a[target=preview]").click()
        expect(tray).to_be_visible()
        chrome = tray.locator(f'{chrome_selector}[data-output-group="metadata"]')
        expect(chrome).to_have_count(1)
        expect(chrome).to_be_visible()
        cards = tray.locator('.thumb-card[data-output-group="metadata"]')
        assert cards.count() >= 1

        if deferred:
            # An explicit shared hash for an undeclared file still performs
            # discovery without requiring a visit to the Other files card.
            shared = browser.new_page()
            with shared.expect_response(lambda response: "discover_outputs=1" in response.url) as discovery:
                shared.goto(url + "#later-note.txt")
            assert discovery.value.status == 200
            expect(shared.frame_locator("#main-frame").locator("body")).to_contain_text("A later local note")
        browser.close()
