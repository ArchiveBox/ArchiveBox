"""Exercise schedule shortcuts through a real importer form and browser."""

import pytest
from playwright.sync_api import expect, sync_playwright

from archivebox.importers.models import ImporterSource
from archivebox.machine.models import Machine


@pytest.mark.django_db(transaction=True)
def test_schedule_shortcuts_overwrite_without_submitting(live_server, admin_user, browser_runtime):
    machine = Machine.current()
    assert machine.config is not None
    machine.config.update(BASE_URL=live_server.url, SERVER_SECURITY_MODE="safe-onedomain-nojsreplay")
    machine.save(update_fields=["config"])
    url = f"{live_server.url}/admin/importers/new/importer_rss/feed/"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.goto(f"{live_server.url}/admin/login/?next=/admin/importers/new/importer_rss/feed/")
        page.get_by_label("Username:", exact=True).fill(admin_user.username)
        page.get_by_label("Password:", exact=True).fill("testpassword")
        page.get_by_role("button", name="Log in", exact=True).click()
        # The native disclosure works before the deferred schedule script has registered its click handler.
        page.wait_for_url(url, wait_until="domcontentloaded")
        page.get_by_text("Advanced options", exact=True).click()
        field = page.get_by_label("Schedule:", exact=True)
        repeat = page.get_by_label("Repeat interval")
        advanced = page.get_by_role("button", name="Advanced", exact=True)
        expect(field).to_be_hidden()
        advanced.click()
        expect(field).to_be_focused()
        field.fill("0 */6 * * *")
        repeat.select_option(label="Daily")
        expect(field).to_have_value("daily")
        repeat.focus()
        repeat.press("w")
        expect(field).to_have_value("weekly")
        expect(repeat).to_be_focused()
        repeat.select_option(label="Daily")
        expect(field).to_have_value("daily")
        advanced.click()
        expect(field).to_be_hidden()
        advanced.click()
        expect(field).to_be_focused()
        field.fill("0 3 * * 1")
        expect(field).to_have_value("0 3 * * 1")
        assert page.url == url
        geometry = page.locator(".schedule-presets").evaluate("""element => {
            const input = element.querySelector('input[type=text]').getBoundingClientRect();
            const row = element.querySelector('.schedule-presets-row').getBoundingClientRect();
            return {inputTop: input.top, inputRight: input.right, rowBottom: row.bottom,
                    rowRight: row.right, rowLeft: row.left, viewport: innerWidth};
        }""")
        assert geometry["rowBottom"] <= geometry["inputTop"]
        assert geometry["rowRight"] <= geometry["inputRight"]
        assert 0 <= geometry["rowLeft"] < geometry["rowRight"] <= geometry["viewport"]
        browser.close()
    assert not ImporterSource.objects.exists()
