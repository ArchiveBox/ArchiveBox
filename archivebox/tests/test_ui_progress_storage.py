"""Progress storage labels describe the recorded capture bytes at small sizes."""

from pathlib import Path
import re
from urllib.parse import urlsplit

import pytest


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("size", "label"),
    [(0, None), (13303, None), (1024**2, None), (193 * 1024**2, None), (1024**3 - 1, None), (1024**3, "1 GB")],
)
def test_progress_storage_uses_capture_size_units(live_server, browser_runtime, admin_user, crawl, size, label):
    from django.core.cache import cache
    from playwright.sync_api import expect, sync_playwright

    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.machine.models import Machine

    cache.clear()
    machine = Machine.current()
    port = urlsplit(live_server.url).port
    machine.config = {**(machine.config or {}), "BASE_URL": f"http://archivebox.localhost:{port}"}
    machine.save(update_fields=["config"])
    snapshot = Snapshot.objects.create(url="https://example.com/storage", title="Stored capture", crawl=crawl, status="sealed")
    output = Path(snapshot.output_dir) / "title/title.txt"
    output.parent.mkdir(parents=True, exist_ok=True)
    # The size boundary needs a real file but no gigabyte of allocated data.
    with output.open("wb") as stream:
        stream.truncate(size)
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="title",
        hook_name="on_Snapshot__54_title.js",
        status="succeeded",
        output_str="title/title.txt",
        output_size=output.stat().st_size,
        output_files={"title.txt": {"size": size, "mimetype": "text/plain"}},
    )
    snapshot.refresh_from_db()
    assert snapshot.output_size == size
    # This collection is idle. A queued crawl keeps Details visible during setup.
    assert crawl.seal()

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
            page = browser.new_page(viewport={"width": 1600, "height": 900})
            page.goto(f"http://admin.archivebox.localhost:{port}/admin/login/?next=/admin/")
            page.locator("#id_username").fill(admin_user.username)
            page.locator("#id_password").fill("testpassword")
            page.get_by_role("button", name="Log in", exact=True).click()
            storage = page.locator("#metric-storage")
            # Wait for the sampler before checking that a small collection stays hidden.
            expect(page.locator("#metric-throughput")).to_have_attribute("data-sample-times", re.compile(r"\[\d+"))
            expect(page.locator("#metric-throughput")).to_be_hidden()
            expect(page.locator("#metric-status")).to_be_hidden()
            expect(storage.locator("#metric-nodes")).to_be_hidden()
            if label is None:
                expect(storage).to_be_hidden()
                if not page.locator(".metric-badge:not([hidden])").count():
                    expect(page.locator("#progress-monitor")).to_be_hidden()
            else:
                expect(storage).to_be_visible()
                expect(storage).to_have_text(label)
                expect(storage.locator("svg:visible")).to_have_count(1)
            browser.close()
    finally:
        cache.clear()
