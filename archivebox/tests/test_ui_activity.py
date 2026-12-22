from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright


@pytest.mark.django_db
def test_activity_requires_admin_session(client, django_user_model, admin_user):
    path = "/admin/activity/"
    host = "admin.archivebox.localhost"
    assert client.get(path, HTTP_HOST=host).url.endswith("/admin/login/?next=/admin/activity/")

    user = django_user_model.objects.create_user(username="activity-viewer")
    client.force_login(user)
    assert client.get(path, HTTP_HOST=host).url.endswith("/admin/login/?next=/admin/activity/")

    client.force_login(admin_user)
    response = client.get(path, HTTP_HOST=host)
    assert response.status_code == 200
    assert b'name="csrfmiddlewaretoken"' in response.content
    assert "no-store" in response.headers["Cache-Control"]


@pytest.mark.django_db(transaction=True)
def test_activity_expands_without_changing_desktop_preference(admin_user, live_server, browser_runtime):
    from archivebox.crawls.models import Crawl
    from archivebox.machine.models import Machine

    port = urlsplit(live_server.url).port
    origin = f"http://admin.archivebox.localhost:{port}"
    machine = Machine.current()
    machine.config = {**machine.config, "BASE_URL": f"http://archivebox.localhost:{port}"}
    machine.save(update_fields=["config"])

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.goto(f"{origin}/admin/login/?next=/admin/")
        page.locator("#id_username").fill(admin_user.username)
        page.locator("#id_password").fill("testpassword")
        page.locator('input[type="submit"]').click()
        page.wait_for_url("**/admin/")
        page.evaluate("localStorage.setItem('progress-monitor-collapsed', 'true')")

        with page.expect_response(
            lambda response: urlsplit(response.url).path == "/progress.json" and "tree=0" not in response.url,
        ) as progress:
            page.goto(f"{origin}/admin/activity/")
        assert progress.value.ok
        assert "active_crawls" in progress.value.json()
        expect(page.locator("#progress-monitor .progress-content")).to_be_visible()
        expect(page.locator("#progress-collapse")).to_be_hidden()
        assert page.locator("#header").count() == 0
        # An empty poll follows a separate rendering path from a populated tree.
        expect(page.locator("#idle-message")).to_contain_text("No active crawls")
        created = page.request.post(
            f"{origin}/api/v1/crawls/crawls",
            headers={
                "X-ArchiveBox-API-Key": page.evaluate("window.ARCHIVEBOX_API_KEY"),
                "X-CSRFToken": page.locator("[name=csrfmiddlewaretoken]").first.input_value(),
                "Referer": page.url,
            },
            data={"urls": ["https://www.python.org/community/"]},
        )
        assert created.ok, created.text()
        crawl_id = created.json()["id"]
        expect(page.get_by_title("Pause crawl")).to_be_visible()
        expect(page.locator("#idle-message")).to_be_hidden()
        with page.expect_response(
            lambda response: response.request.method == "PATCH" and f"/api/v1/crawls/crawl/{crawl_id}" in response.url,
        ) as paused:
            page.get_by_title("Pause crawl").click()
        assert paused.value.ok

        page.set_viewport_size({"width": 1200, "height": 800})
        page.goto(f"{origin}/admin/")
        expect(page.locator("#progress-collapse")).to_be_visible()
        expect(page.locator("#progress-collapse")).to_have_attribute("aria-expanded", "false")
        browser.close()

    crawl = Crawl.objects.get(pk=crawl_id)
    assert crawl.is_paused


@pytest.mark.django_db(transaction=True)
def test_parallel_crawls_start_compact_and_keep_selection(admin_user, live_server, browser_runtime):
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl
    from archivebox.machine.models import Machine

    port = urlsplit(live_server.url).port
    machine = Machine.current()
    machine.config = {**machine.config, "BASE_URL": f"http://archivebox.localhost:{port}"}
    machine.save(update_fields=["config"])
    for url in ["https://news.ycombinator.com/", "https://archive.org/", "https://www.python.org/", "https://www.djangoproject.com/"]:
        crawl = Crawl.objects.create(urls=url, created_by=admin_user, status=Crawl.StatusChoices.STARTED)
        Snapshot.objects.create(crawl=crawl, url=url)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.goto(f"http://admin.archivebox.localhost:{port}/admin/login/?next=/admin/activity/")
        page.locator("#id_username").fill(admin_user.username)
        page.locator("#id_password").fill("testpassword")
        page.locator('input[type="submit"]').click()
        cards = page.locator(".crawl-item")
        expect(cards).to_have_count(4)
        expect(cards.locator(".snapshot-item")).to_have_count(0)
        expect(cards.locator(".crawl-toggle[aria-expanded=false]")).to_have_count(4)
        expect(cards.locator(".status-badge.started")).to_have_count(0)
        expect(cards.locator(".crawl-progress .progress-bar")).to_have_count(4)
        expect(cards.locator(".crawl-title-link").filter(has_text="Crawl Job: python.org")).to_have_count(1)
        for width in (1440, 390):
            page.set_viewport_size({"width": width, "height": 900})
            assert cards.first.evaluate("""el => {
                const badges = el.querySelectorAll('.crawl-toggle, .crawl-title-link, .crawl-badge, .duration-badge, .status-badge, .crawl-actions');
                const centers = Array.from(badges).filter(badge => badge.offsetWidth).map(badge => {
                    const box = badge.getBoundingClientRect();
                    return box.top + box.height / 2;
                });
                return el.querySelectorAll('.crawl-stats .crawl-badge').length === 1
                    && el.querySelector('.crawl-stats .done').textContent.trim() === '0/1'
                    && !el.querySelector('.crawl-stats .pid-label, .crawl-stats .failed') && el.querySelector('.duration-badge')
                    && Math.max(...centers) - Math.min(...centers) < 1
                    && el.scrollWidth <= el.clientWidth;
            }""")
        expect(cards.locator(".crawl-title-link")).to_have_text(["Crawl"] * 4, use_inner_text=True)
        expect(cards.locator(".duration-badge").first).to_be_hidden()
        cards.last.locator(".crawl-toggle").click()
        expect(cards.last.locator(".snapshot-item")).to_have_count(1)
        with page.expect_response(lambda r: urlsplit(r.url).path == "/progress.json") as poll:
            pass
        assert sum(len(row["active_snapshots"]) for row in poll.value.json()["active_crawls"]) == 1
        expect(cards.last.locator(".snapshot-item")).to_be_visible()
        cards.last.locator(".crawl-toggle").press("Enter")
        expect(cards.locator(".snapshot-item")).to_have_count(0)
        browser.close()
