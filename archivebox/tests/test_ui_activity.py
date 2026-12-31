from concurrent.futures import ThreadPoolExecutor

from archivebox.tests.conftest import live_api_request, set_machine_config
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
    from django.db import connections

    from archivebox.crawls.models import Crawl

    port = urlsplit(live_server.url).port
    origin = f"http://admin.archivebox.localhost:{port}"
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")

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
        # Chromium resolves *.localhost internally. Playwright's request client
        # uses system DNS, so use the live API on loopback with its real Host.
        token = page.evaluate("window.ARCHIVEBOX_API_KEY")
        created = live_api_request(
            port,
            "POST",
            "/api/v1/crawls/crawls",
            api_token=token,
            json={"urls": ["https://www.python.org/community/"]},
        )
        assert created.status_code == 200, created.text
        crawl_id = created.json()["id"]
        start = page.get_by_title("Start crawl now")
        expect(start).to_have_text("▶")
        expect(page.get_by_title("Pause crawl")).to_have_count(0)
        expect(page.locator("#idle-message")).to_be_hidden()
        with page.expect_response(
            lambda response: response.request.method == "PATCH" and f"/api/v1/crawls/crawl/{crawl_id}" in response.url,
        ) as promoted:
            start.click()
        assert promoted.value.ok
        assert promoted.value.json()["retry_at"] > created.json()["retry_at"]

        # Start now promotes a queued job. Only the worker can claim it and
        # advance its lifecycle. Keep Django writes off Playwright's event loop.
        assert promoted.value.json()["status"] == "queued"

        def start_crawl():
            try:
                crawl = Crawl.objects.get(pk=crawl_id)
                assert crawl.claim_processing_lock()
                assert crawl.advance_lifecycle()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as worker:
            worker.submit(start_crawl).result()
        expect(page.get_by_title("Pause crawl")).to_be_visible()
        with page.expect_response(
            lambda response: response.request.method == "PATCH" and f"/api/v1/crawls/crawl/{crawl_id}" in response.url,
        ) as paused:
            page.get_by_title("Pause crawl").click()
        assert paused.value.ok

        # The paused card leaves two regular slots for queued jobs. Those
        # two still count toward the five newest above the separator.
        for module in "os sys pathlib time re json asyncio ssl socket csv math".split():
            submitted = live_api_request(
                port,
                "POST",
                "/api/v1/crawls/crawls",
                api_token=token,
                json={"urls": [f"https://docs.python.org/3/library/{module}.html"]},
            )
            assert submitted.status_code == 200, submitted.text
        expect(page.locator("#crawl-tree > .progress-overflow-note")).to_have_text("Show 1 more queued crawl")
        expect(page.locator("#crawl-tree > .crawl-item.queued")).to_have_count(10)
        expect(page.locator("#crawl-tree > .progress-overflow-note ~ .crawl-item.queued")).to_have_count(5)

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

    port = urlsplit(live_server.url).port
    origin = f"http://admin.archivebox.localhost:{port}"
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    for url in ["https://news.ycombinator.com/", "https://archive.org/", "https://www.python.org/", "https://www.djangoproject.com/"]:
        crawl = Crawl.objects.create(urls=url, created_by=admin_user, status=Crawl.StatusChoices.STARTED)
        Snapshot.objects.create(crawl=crawl, url=url)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.goto(f"{origin}/admin/login/?next=/admin/activity/")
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

        # Leave all running cards in place so Play and Pause share a column.
        token = page.evaluate("window.ARCHIVEBOX_API_KEY")
        for domain in ("www.sqlite.org", "go.dev", "www.postgresql.org", "developer.mozilla.org"):
            submitted = live_api_request(port, "POST", "/api/v1/crawls/crawls", api_token=token, json={"urls": [f"https://{domain}/"]})
            assert submitted.status_code == 200, submitted.text
        queued = page.locator(".crawl-item.queued")
        expect(queued).to_have_count(4)
        expect(queued.last.locator(".crawl-title-link")).to_have_text("Crawl Job: sqlite.org (from API)")
        expect(queued.locator("time[datetime]")).to_have_count(4)
        assert queued.last.locator("time").evaluate("""el => {
            const date = new Date(el.dateTime);
            const exact = new Intl.DateTimeFormat(undefined, {dateStyle: 'medium', timeStyle: 'medium'});
            const relative = new Intl.RelativeTimeFormat(undefined, {numeric: 'auto', style: 'short'});
            return el.title === exact.format(date)
                && Array.from({length: 60}, (_, s) => relative.format(-s, 'second')).includes(el.textContent);
        }""")
        for width in (390, 1440):
            page.set_viewport_size({"width": width, "height": 900})
            assert cards.evaluate_all("""cards => {
                const positions = cards.map(c => c.querySelector('.crawl-action-btn').getBoundingClientRect().left);
                const height = cards[0].getBoundingClientRect().height;
                return Math.max(...positions) - Math.min(...positions) < 1
                    && cards.every(c => c.getBoundingClientRect().height === height
                        && c.querySelector('.crawl-title-link strong').innerText.startsWith('Crawl')
                        && c.querySelector('.crawl-progress .progress-bar'));
            }""")
        queued.last.locator(".crawl-toggle").click()
        expect(queued.last.locator(".crawl-queued")).to_contain_text("https://www.sqlite.org/")
        queued.last.locator(".crawl-toggle").click()
        expect(queued.locator(".crawl-queued")).to_have_count(0)
        browser.close()
