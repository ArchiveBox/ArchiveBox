"""Read and annotate real snapshot outputs through the admin."""

from html import unescape
from pathlib import Path

import pytest
from django.test import Client
from django.urls import reverse
from lxml.html import fromstring

from archivebox.core.models import ArchiveResult
from archivebox.tests.conftest import ADMIN_TEST_HOST

pytestmark = pytest.mark.django_db


@pytest.fixture
def saved_article(snapshot):
    article = Path(snapshot.output_dir) / "readability" / "content.txt"
    article.parent.mkdir(parents=True)
    original = (Path(__file__).parent / "fixtures/crontab-resources/OFL.txt").read_bytes()
    article.write_bytes(original)
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="readability",
        status="succeeded",
        output_files={"content.txt": {"size": len(original), "mimetype": "text/plain"}},
    )
    return article, original


def test_reader_notes_and_review(admin_client, snapshot, saved_article):
    url = f"/admin/core/snapshot/{snapshot.pk}/reader/"
    review = "/admin/core/snapshot/review/"
    host = {"HTTP_HOST": ADMIN_TEST_HOST}
    article, original = saved_article
    page = admin_client.get(url, **host)
    assert page.status_code == 200
    assert "SIL OPEN FONT LICENSE" in fromstring(page.content).get_element_by_id("article").text_content()
    client = Client(HTTP_HOST=ADMIN_TEST_HOST)
    assert client.get(url).status_code == 302
    assert client.get(review).status_code == 302
    notes = "> SIL OPEN FONT LICENSE\n\nResearch & <script>alert(1)</script>"
    form = {"notes": notes, "original": ""}
    response = admin_client.post(url, form, **host)
    assert response.status_code == 200
    snapshot.refresh_from_db()
    assert unescape(snapshot.notes) == notes
    assert admin_client.post(url, {**form, "notes": "overwritten"}, **host).status_code == 409
    snapshot.refresh_from_db()
    assert unescape(snapshot.notes) == notes
    for path in (url, review, review + "?view=notes&q=Research"):
        response = admin_client.get(path, **host)
        assert response.status_code == 200
        assert b"Research" in response.content
        assert b"<script>alert(1)</script>" not in response.content
    assert b"Research" not in admin_client.get(review + "?view=notes&q=unrelated", **host).content
    assert article.read_bytes() == original


def test_reader_tags_and_missing_output(admin_client, snapshot):
    host = {"HTTP_HOST": ADMIN_TEST_HOST}
    snapshot.save_tags(["existing"])
    url = reverse("admin:core_snapshot_reader", args=[snapshot.pk])
    assert admin_client.get(url, **host).status_code == 200
    for enabled in ("1", "1", "0"):
        response = admin_client.post(url, {"tag": "read-later", "enabled": enabled}, **host)
        assert response.status_code == 200
        assert snapshot.tags.filter(name="read-later").count() == int(enabled)
        review = admin_client.get("/admin/core/snapshot/review/?view=read-later", **host)
        assert (url.encode() in review.content) == (enabled == "1")
    assert list(snapshot.tags.values_list("name", flat=True)) == ["existing"]
    assert admin_client.post(url, {"tag": "existing", "enabled": "0"}, **host).status_code == 400


def test_review_duplicate_urls_and_favorites(admin_client, snapshot, admin_user):
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl

    crawl = Crawl.objects.create(urls=snapshot.url, created_by=admin_user)
    repeat = Snapshot.objects.create(crawl=crawl, url=snapshot.url, title="Later capture")
    single = Snapshot.objects.create(crawl=crawl, url="https://www.darktable.org/", title="Darktable")
    host = {"HTTP_HOST": ADMIN_TEST_HOST}
    path = "/admin/core/snapshot/review/"
    assert [row.pk for row in admin_client.get(path, {"view": "duplicates"}, **host).context["cards"]] == [repeat.pk]
    single.save_tags(["⭐ Research"])
    admin_client.post(reverse("admin:core_snapshot_reader", args=[repeat.pk]), {"tag": "⭐️", "enabled": "1"}, **host)
    assert {row.pk for row in admin_client.get(path, {"view": "⭐️"}, **host).context["cards"]} == {single.pk, repeat.pk}


def test_reader_view_only(client, snapshot, django_user_model):
    from django.contrib.auth.models import Permission

    reader = django_user_model.objects.create_user("reader", is_staff=True)
    client.force_login(reader)
    host = {"HTTP_HOST": ADMIN_TEST_HOST}
    path = reverse("admin:core_snapshot_reader", args=[snapshot.pk])
    assert client.get(path, **host).status_code == 403
    assert client.get(reverse("admin:core_snapshot_review"), **host).status_code == 403
    reader.user_permissions.add(Permission.objects.get(codename="view_snapshot", content_type__app_label="core"))
    response = client.get(path, **host)
    assert response.status_code == 200
    assert fromstring(response.content).xpath('//textarea[@id="notes" and @readonly]')
    assert client.post(path, {"notes": "changed", "original": ""}, **host).status_code == 403
    assert client.post(path, {"tag": "read-later", "enabled": "1"}, **host).status_code == 403
    snapshot.refresh_from_db()
    assert not snapshot.notes and set(snapshot.tags.values_list("name", flat=True)) == {"alpha", "beta"}


def test_review_pagination_and_daily_rotation(admin_client, crawl):
    from archivebox.core.models import Snapshot
    from archivebox.core.reader import PAGE_SIZE

    rows = [
        Snapshot.objects.create(crawl=crawl, url=f"https://news.ycombinator.com/item?id={50900902 + i}", notes="Reading")
        for i in range(PAGE_SIZE + 1)
    ]
    path = reverse("admin:core_snapshot_review")
    host = {"HTTP_HOST": ADMIN_TEST_HOST}
    daily = admin_client.get(path, **host).context["cards"]
    assert len(set(daily)) == PAGE_SIZE
    assert daily == admin_client.get(path, **host).context["cards"]
    first = admin_client.get(path, {"view": "notes"}, **host).context
    last = admin_client.get(path, {"view": "notes", "before": first["before"]}, **host).context
    assert first["cards"] + last["cards"] == sorted(rows, key=lambda row: row.pk, reverse=True)
    assert last["before"] is None


@pytest.mark.django_db(transaction=True)
def test_browser_highlight_and_download(admin_user, live_server, browser_runtime, snapshot, saved_article):
    from urllib.parse import urlsplit

    from playwright.sync_api import expect, sync_playwright

    from archivebox.machine.models import Machine

    port = urlsplit(live_server.url).port
    machine = Machine.current()
    machine.config = {**machine.config, "BASE_URL": f"http://archivebox.localhost:{port}"}
    machine.save(update_fields=["config"])
    host = f"http://admin.archivebox.localhost:{port}"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.goto(host + "/admin/login/")
        page.locator("#id_username").fill(admin_user.username)
        page.locator("#id_password").fill("testpassword")
        page.locator('input[type="submit"]').click()
        page.goto(host + reverse("admin:core_snapshot_reader", args=[snapshot.pk]))
        page.locator("#article").dblclick(position={"x": 32, "y": 13})
        expect(page.locator("#highlight")).to_be_enabled()
        page.locator("#highlight").click()
        expect(page.locator("#save-status")).to_have_text("Saved")
        page.reload()
        expect(page.locator("#passages button")).to_have_text("Copyright")
        page.locator("#theme").click()
        assert page.locator("#notes").evaluate("el => getComputedStyle(el).color !== getComputedStyle(el).backgroundColor")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.locator(".reading-bar").get_by_text("Review", exact=True).click()
        expect(page.locator(".review-notes")).to_have_text("> Copyright")
        with page.expect_download() as download:
            page.locator("#download-notes").click()
        markdown = download.value.path().read_text()
        assert snapshot.url in markdown and "> Copyright" in markdown
        browser.close()


def test_reader_switches_between_declared_text_outputs(admin_client, snapshot, saved_article):
    article, original = saved_article
    text = article.parent.parent / "liteparse" / "document.txt"
    text.parent.mkdir()
    content = (Path(__file__).parent / "fixtures/model-preview/LICENSE.txt").read_bytes()
    text.write_bytes(content)
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="liteparse",
        status="succeeded",
        output_files={"document.txt": {"size": len(content), "mimetype": "text/plain"}},
    )
    url = reverse("admin:core_snapshot_reader", args=[snapshot.pk])
    default = admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
    assert default.context["source"] == "readability/content.txt"
    assert "liteparse/document.txt" in default.context["sources"]
    selected = admin_client.get(url, {"source": "liteparse/document.txt"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert selected.context["article"].startswith(content.decode().strip().splitlines()[0])
    assert admin_client.get(url, {"source": "../ArchiveBox.conf"}, HTTP_HOST=ADMIN_TEST_HOST).status_code == 404
    assert original == article.read_bytes()
