import asyncio
import time

import pytest

MINUTE = "min:iface__ip_public"
DAY = "day:global"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "algorithm,domain,scope",
    [
        ("urls-one-by-one", "postgresql.org", MINUTE),
        ("urls-all-at-once", "sqlite.org", "min:global"),
        ("urls-one-by-one", "mozilla.org", "day:iface__ip_public"),
        ("urls-all-at-once", "wikipedia.org", DAY),
    ],
)
def test_bandwidth_refills_from_another_site(crawl, algorithm, domain, scope):
    from django.utils import timezone
    from archivebox.core.models import Snapshot
    from archivebox.workers.runner import CrawlRunner
    from archivebox.config.common import get_config
    from archivebox.machine.models import Machine
    from archivebox.personas.models import Persona

    crawl.persona = Persona.objects.create(name=algorithm, config={"DOMAIN_RATE_LIMITS": {domain: {scope: 1}}})
    crawl.save()
    machine = Machine.objects.get(pk=Machine.current().pk)
    machine.config = {"DOMAIN_RATE_LIMITS": {"*": {MINUTE: 120}, domain: {MINUTE: 5, DAY: 900}}}
    assert get_config(machine=machine, crawl=crawl)["DOMAIN_RATE_LIMITS"] == {
        "*": {MINUTE: 120},
        domain: {**machine.config["DOMAIN_RATE_LIMITS"][domain], scope: 1},
    }
    first, second, other = (
        Snapshot.objects.create(crawl=crawl, url=url, retry_at=timezone.now(), status="queued")
        for url in (f"https://www.{domain}/about.html", f"https://www.{domain}/docs.html", "https://www.python.org/")
    )
    runner = CrawlRunner(crawl, config_overrides={"CRAWL_ALGORITHM": algorithm})
    try:
        runner.load_run_state()
        assert runner.base_config["DOMAIN_RATE_LIMITS"] == {"*": {MINUTE: 2000}, domain: {scope: 1}}
        assert runner.admit_snapshot
        assert runner.pending_snapshot_ids([], 0) == []
        assert runner.pending_snapshot_ids([], 3) == [first.pk, other.pk]
        assert runner.pending_snapshot_ids([first.pk, other.pk], 1) == []
        second.refresh_from_db()
        assert second.status == "queued" and second.retry_at > timezone.now()
        assert (second.retry_at - timezone.now()).total_seconds() == pytest.approx(86400 if scope.startswith("day:") else 60, abs=1)
    finally:
        asyncio.run(runner.bus.destroy(clear=False))


@pytest.mark.django_db(transaction=True)
def test_retry_after_releases_capture_and_retries_once(crawl, httpserver, cached_abxpkg_lib_dir):
    from archivebox.core.models import Snapshot
    from archivebox.workers.runner import run_crawl
    from django.utils import timezone

    httpserver.expect_request("/overloaded").respond_with_data(
        "Back later",
        status=503,
        headers={"Retry-After": "4"},
        content_type="text/html",
    )
    crawl.urls = httpserver.url_for("/overloaded")
    crawl.config = {"PLUGINS": "chrome"}
    crawl.save()
    row = Snapshot.objects.create(crawl=crawl, url=crawl.urls, status="queued", retry_at=timezone.now())
    start = timezone.now()
    run_crawl(str(crawl.pk), show_progress=False)
    row.refresh_from_db()
    result = row.archiveresult_set.get(hook_name__contains="chrome_navigate")
    assert result.status == "failed" and result.output_json["status"] == 503
    assert row.status == "queued" and row.retry_at == result.retry_at
    assert (row.retry_at - start).total_seconds() >= 6
    assert len([r for r, _ in httpserver.log if r.path == "/overloaded"]) == 1

    time.sleep(max(0, (row.retry_at - timezone.now()).total_seconds()))
    run_crawl(str(crawl.pk), show_progress=False)
    row.refresh_from_db()
    assert row.status == "sealed" and row.retry_at is None
    assert len([r for r, _ in httpserver.log if r.path == "/overloaded"]) == 2


@pytest.mark.django_db
def test_domain_rate_limits_editor(admin_client):
    from archivebox.machine.models import Machine
    from archivebox.tests.conftest import ADMIN_TEST_HOST

    url = "/admin/bandwidth/?tab=limits"
    page = admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
    assert b"Domain Rate Limits" in page.content and b'value="2000"' in page.content
    data = {
        "domain": ["*", "sqlite.org"],
        MINUTE: ["2000", "120"],
        DAY: ["", "5000"],
        "min:global": ["", ""],
        "day:iface__ip_public": ["", ""],
    }
    assert admin_client.post(url, data, HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    assert Machine.current().config["DOMAIN_RATE_LIMITS"] == {"*": {MINUTE: 2000}, "sqlite.org": {MINUTE: 120, DAY: 5000}}
    data[MINUTE][1] = "-1"
    assert admin_client.post(url, data, HTTP_HOST=ADMIN_TEST_HOST).status_code == 400
    assert Machine.current().config["DOMAIN_RATE_LIMITS"]["sqlite.org"][MINUTE] == 120
