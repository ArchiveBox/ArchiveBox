import asyncio
import time

from archivebox.tests import require
import pytest

MINUTE = "min:iface__ip_public"
DAY = "day:global"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "algorithm,domain,scope,wildcard,other_domain",
    [
        ("urls-one-by-one", "postgresql.org", MINUTE, False, "python.org"),
        ("urls-all-at-once", "sqlite.org", "min:global", False, "rust-lang.org"),
        ("urls-one-by-one", "mozilla.org", "day:iface__ip_public", False, "linuxfoundation.org"),
        ("urls-all-at-once", "wikipedia.org", DAY, False, "debian.org"),
        ("urls-all-at-once", "django-cms.org", MINUTE, True, "djangoproject.com"),
        ("urls-one-by-one", "w3.org", "min:global", True, "w3schools.com"),
        ("urls-all-at-once", "gnu.org", "day:iface__ip_public", True, "fsf.org"),
        ("urls-one-by-one", "kernel.org", DAY, True, "kernelnewbies.org"),
    ],
)
def test_bandwidth_refills_from_another_site(crawl, algorithm, domain, scope, wildcard, other_domain, admin_client):
    from django.urls import reverse
    from django.utils import timezone
    from archivebox.tests.conftest import ADMIN_TEST_HOST
    from archivebox.core.models import Snapshot
    from archivebox.workers.runner import CrawlRunner
    from archivebox.config.common import get_config
    from archivebox.machine.models import Machine
    from archivebox.personas.models import Persona

    # Exercise each scope both as a wildcard and a domain override.
    target = "*" if wildcard else domain
    crawl.persona = Persona.objects.create(name=algorithm, config={"BANDWIDTH_PER_DOMAIN": {target: {scope: 1}}})
    crawl.save()
    machine = Machine.objects.get(pk=Machine.current().pk)
    machine.config = {"BANDWIDTH_PER_DOMAIN": {"*": {MINUTE: 120}, domain: {MINUTE: 5, DAY: 900}}}
    expected = dict(machine.config["BANDWIDTH_PER_DOMAIN"])
    expected[target] = {**expected[target], scope: 1}
    assert get_config(machine=machine, crawl=crawl)["BANDWIDTH_PER_DOMAIN"] == expected
    first, second, other = (
        Snapshot.objects.create(crawl=crawl, url=url, retry_at=timezone.now(), status="queued")
        for url in (f"https://www.{domain}/about.html", f"https://www.{domain}/docs.html", f"https://www.{other_domain}/")
    )
    runner = CrawlRunner(crawl, config_overrides={"CRAWL_ALGORITHM": algorithm})
    try:
        asyncio.run(runner.load())
        expected = {"*": {MINUTE: 2000}}
        expected.setdefault(target, {})[scope] = 1
        assert runner.base_config["BANDWIDTH_PER_DOMAIN"] == expected
        assert runner.admit_snapshot
        assert runner.pending([], 0) == []
        assert runner.pending([], 3) == [first.pk, other.pk]
        assert runner.pending([first.pk, other.pk], 1) == []
        second.refresh_from_db()
        assert second.status == "queued" and second.retry_at > timezone.now()
        assert (second.retry_at - timezone.now()).total_seconds() == pytest.approx(86400 if scope.startswith("day:") else 60, abs=1)
        # Another queued snapshot can have the same timestamp for an unrelated reason.
        Snapshot.objects.filter(pk=other.pk).update(retry_at=second.retry_at)
        until = int(second.retry_at.timestamp() * 1000)
        page = admin_client.get("/admin/core/snapshot/", HTTP_HOST=ADMIN_TEST_HOST)
        assert page.content.count(f'data-rate-limited-until="{until}"'.encode()) == 1
        progress = admin_client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST).json()
        active = next(c for c in progress["active_crawls"] if c["id"] == str(crawl.pk))
        delayed = next(row for row in active["active_snapshots"] if row[0] == str(second.pk))
        from archivebox.core.routes_util import domain_favicon_url

        assert delayed[3:] == ["queued", until, domain_favicon_url(second.url)]
    finally:
        asyncio.run(runner.bus.destroy(clear=False))


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("status", [429, 503])
def test_retry_after_releases_capture_and_retries_once(crawl, httpserver, cached_abxpkg_lib_dir, status, admin_client):
    from archivebox.tests.conftest import ADMIN_TEST_HOST
    from archivebox.core.models import Snapshot
    from archivebox.workers.runner import run_crawl
    from django.utils import timezone

    # Chrome starts the cooldown when the response arrives. Leave room for
    # browser shutdown before Live Progress hides the expired deadline.
    retry_after = 20
    httpserver.expect_request("/overloaded").respond_with_data(
        "Back later",
        status=status,
        headers={"Retry-After": str(retry_after)},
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
    assert result.status == "failed" and result.output_json["status"] == status
    assert row.status == "queued" and row.retry_at == result.retry_at
    crawl.refresh_from_db()
    assert crawl.status == "queued" and crawl.retry_at == row.retry_at
    query = {"crawl_id": str(crawl.pk), "expanded_crawl": str(crawl.pk)}
    card = admin_client.get("/progress.json", query, HTTP_HOST=ADMIN_TEST_HOST).json()["active_crawls"][0]
    assert card["retry_at"] == card["rate_limited_until"] == int(row.retry_at.timestamp() * 1000)
    assert card["active_snapshots"][0]["retry_history"][0]["reason"].startswith(f"HTTP {status} ")
    assert (row.retry_at - start).total_seconds() >= retry_after + 2
    assert len([r for r, _ in httpserver.log if r.path == "/overloaded"]) == 1

    time.sleep(max(0, (row.retry_at - timezone.now()).total_seconds()))
    run_crawl(str(crawl.pk), show_progress=False)
    row.refresh_from_db()
    assert row.status == "sealed" and row.retry_at is None
    crawl.refresh_from_db()
    assert crawl.status == "sealed" and crawl.retry_at is None
    assert len([r for r, _ in httpserver.log if r.path == "/overloaded"]) == 2


@pytest.mark.django_db
def test_domain_rate_limits_editor(admin_client):
    import json
    from django.urls import reverse
    from archivebox.machine.forms import MachineAdminForm
    from archivebox.machine.models import Machine
    from archivebox.tests.conftest import ADMIN_TEST_HOST, set_machine_config

    url = "/admin/bandwidth/?tab=limits"
    page = admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
    assert b"Domain Rate Limits" in page.content and b'value="2000"' in page.content
    assert b"Req / per minute / per ArchiveBox IP" in page.content
    # An upgrade must show existing limits until the user saves an edit.
    set_machine_config(DOMAIN_RATE_LIMITS={"sqlite.org": {MINUTE: 60}})
    page = admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
    assert b'for sqlite.org" value="60"' in page.content
    data = {
        "domain": ["*", "sqlite.org"],
        MINUTE: ["2000", "120"],
        DAY: ["12000", "5000"],
        "min:global": ["3000", ""],
        "day:iface__ip_public": ["6000", "0"],
    }
    assert admin_client.post(url, data, HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    assert require(Machine.current().config)["BANDWIDTH_PER_DOMAIN"] == {
        "*": {MINUTE: 2000, "min:global": 3000, "day:iface__ip_public": 6000, DAY: 12000},
        "sqlite.org": {MINUTE: 120, DAY: 5000, "day:iface__ip_public": 0},
    }
    page = admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
    assert b'for sqlite.org" value="120"' in page.content
    machine = Machine.current()
    settings = reverse("admin:machine_machine_change", args=[machine.pk])
    page = admin_client.get(settings, HTTP_HOST=ADMIN_TEST_HOST)
    assert b'id="bandwidth-ui"' in page.content
    assert b'name="plugin_config__bandwidth__BANDWIDTH_PER_DOMAIN"' in page.content
    editor = admin_client.get(url + "&embedded=1", HTTP_HOST=ADMIN_TEST_HOST)
    assert b'id="domain-limits"' in editor.content and b'id="rules"' in editor.content
    assert b"<form" not in editor.content and b"Save limits" not in editor.content
    form = MachineAdminForm(instance=machine).initial
    form.update(
        config=json.dumps(machine.config),
        stats=json.dumps(machine.stats),
        settings_editor="1",
        settings_changed="BANDWIDTH_PER_DOMAIN",
        plugin_config__bandwidth__BANDWIDTH_PER_DOMAIN='{"sqlite.org":{"min:iface__ip_public":90}}',
        _continue="1",
    )
    assert admin_client.post(settings, form, HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    page = admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
    assert b'for sqlite.org" value="90"' in page.content
    assert admin_client.post(url, data, HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    data[MINUTE][1] = "-1"
    assert admin_client.post(url, data, HTTP_HOST=ADMIN_TEST_HOST).status_code == 400
    assert require(Machine.current().config)["BANDWIDTH_PER_DOMAIN"]["sqlite.org"][MINUTE] == 120


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("enabled", [True, False])
def test_domain_rate_limits_without_default(admin_client, cached_abxpkg_lib_dir, enabled):
    import json
    from django.urls import reverse
    from django.utils import timezone
    from archivebox.crawls.models import Crawl
    from archivebox.machine.forms import MachineAdminForm
    from archivebox.machine.models import Machine
    from archivebox.personas.models import Persona
    from archivebox.tests.conftest import ADMIN_TEST_HOST
    from archivebox.tests.test_ui_add_view import ADD_FORM_DEFAULTS
    from archivebox.workers.runner import run_crawl

    url = "/admin/bandwidth/?tab=limits"
    data = {
        "domain": ["*", "sqlite.org"],
        MINUTE: ["", ""],
        "min:global": ["", ""],
        "day:iface__ip_public": ["", ""],
        DAY: ["", "1"],
    }
    assert admin_client.post(url, data, HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    expected = {"*": {MINUTE: 0}, "sqlite.org": {DAY: 1}}
    assert require(Machine.current().config)["BANDWIDTH_PER_DOMAIN"] == expected
    page = admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
    assert b'value="sqlite.org"' in page.content and b'value="2000"' not in page.content

    if not enabled:
        machine = Machine.current()
        form = MachineAdminForm(instance=machine).initial
        form.update(
            config=json.dumps(machine.config),
            stats=json.dumps(machine.stats),
            settings_editor="1",
            settings_changed="BANDWIDTH_ENABLED",
            plugin_config__bandwidth__BANDWIDTH_ENABLED="false",
            _continue="1",
        )
        settings = reverse("admin:machine_machine_change", args=[machine.pk])
        assert admin_client.post(settings, form, HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
        assert admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST).status_code == 404

    Persona.get_or_create_default()
    urls = ["https://sqlite.org/robots.txt", "https://sqlite.org/docs.html", "https://archivebox.io/robots.txt"]
    response = admin_client.post(
        reverse("add"),
        {**ADD_FORM_DEFAULTS, "url": "\n".join(urls), "main_plugins": ["wget"]},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 302, response.context["form"].errors
    crawl = Crawl.objects.get(urls="\n".join(urls))
    assert crawl.status == "queued"
    run_crawl(str(crawl.pk), show_progress=False)
    crawl.refresh_from_db()
    first, second, other = (crawl.snapshot_set.get(url=link) for link in urls)
    for snapshot in [first, other] if enabled else [first, second, other]:
        assert snapshot.status == "sealed"
        assert snapshot.archiveresult_set.filter(plugin="wget", status="succeeded").exists()
        assert any(f.is_file() and f.stat().st_size for f in (snapshot.output_dir / "wget").rglob("*"))
    if enabled:
        assert second.status == "queued" and second.retry_at > timezone.now()
        assert not second.archiveresult_set.exists()
        assert crawl.status == "queued" and crawl.retry_at == second.retry_at
    else:
        assert crawl.status == "sealed"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("algorithm", ["urls-one-by-one", "urls-all-at-once"])
def test_admission_looks_past_full_window_of_limited_hosts(crawl, algorithm):
    from django.utils import timezone

    from archivebox.core.models import Snapshot
    from archivebox.personas.models import Persona
    from archivebox.workers.runner import CrawlRunner

    now = timezone.now()
    domain = "cern.ch" if algorithm == "urls-all-at-once" else "mit.edu"
    crawl.persona = Persona.objects.create(name=algorithm, config={"BANDWIDTH_PER_DOMAIN": {domain: {MINUTE: 1}}})
    crawl.save()
    rows = [
        Snapshot.objects.create(crawl=crawl, url=f"https://{host}.{domain}/{i}", retry_at=now)
        for i, host in enumerate(["www", "info"] * 33)
    ]
    other = Snapshot.objects.create(crawl=crawl, url="https://www.pythonanywhere.com/", retry_at=now)
    runner = CrawlRunner(crawl, config_overrides={"CRAWL_ALGORITHM": algorithm})
    try:
        asyncio.run(runner.load())
        assert runner.pending([], 1) == [rows[0].pk]
        assert runner.pending([rows[0].pk], 1) == [other.pk]
    finally:
        asyncio.run(runner.bus.destroy(clear=False))


@pytest.mark.django_db(transaction=True)
def test_rate_limited_reservation_allows_peer_takeover(crawl, admin_client):
    from django.core.cache import caches
    from django.urls import reverse
    from django.utils import timezone
    from archivebox.core.models import Snapshot
    from archivebox.crawls.locks import crawl_lifecycle_lock, defer_crawl_on_machine, owned_crawl_ids, queue_crawl_on_machine
    from archivebox.machine.models import Machine, Process
    from archivebox.tests.conftest import ADMIN_TEST_HOST
    from archivebox.tests.test_ui_admin_links import _create_machine

    crawl.status = "queued"
    crawl.retry_at = timezone.now()
    crawl.save()
    Snapshot.objects.create(crawl=crawl, url="https://cds.cern.ch/", retry_at=crawl.retry_at)
    key = crawl.pk.hex
    queue_crawl_on_machine(key, Machine.current().pk)
    deadline = time.time() + 3600
    defer_crawl_on_machine(crawl.pk, deadline)
    # The web worker can serve the same header without the runner's cache.
    caches["progress"].clear()
    response = admin_client.get(reverse("live_progress"), {"expanded_crawl": ""}, HTTP_HOST=ADMIN_TEST_HOST)
    header = next(c for c in response.json()["active_crawls"] if c["id"] == key)
    assert header["status"] == "queued" and header["rate_limited_until"] == int(deadline * 1000)
    reservation = Process.objects.filter(status="queued", env__CRAWL_ID=key)
    peer = _create_machine()
    reservation.update(machine=peer)
    assert not owned_crawl_ids().filter(crawl_id=crawl.pk).exists()
    with crawl_lifecycle_lock(key, blocking=False) as claimed:
        assert claimed
    queue_crawl_on_machine(key, peer.pk)
    assert owned_crawl_ids().filter(crawl_id=crawl.pk).exists()
    with crawl_lifecycle_lock(key, blocking=False) as claimed:
        assert not claimed


@pytest.mark.django_db(transaction=True)
def test_only_retry_hints_set_server_deadline(crawl):
    from datetime import timedelta
    from django.utils import timezone
    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.machine.models import Process
    from archivebox.plugins.host import host
    from archivebox.workers.models import RETRY_AT_MAX

    now = timezone.now()
    deadline = now + timedelta(minutes=5)
    snapshot = Snapshot.objects.create(crawl=crawl, url="https://line-mode.cern.ch/")
    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        process=Process.current(),
        plugin="chrome",
        hook_name="chrome_navigate",
        status="failed",
        start_ts=now,
        retry_at=deadline,
        output_json={"status": 503, "retry_at": deadline.isoformat()},
    )

    def usage():
        rows = [row for row in host.recent_hook_starts(60, persona_setting="BANDWIDTH_PER_DOMAIN") if row[1] == "cern.ch"]
        assert len(rows) == 1
        return rows[0][2], rows[0][4]

    assert usage() == (1, deadline.timestamp())
    # Old results used the queue marker even without a server hint. A recent
    # hook still counts toward usage, but its marker must never block the site.
    result.output_json = {}
    result.retry_at = RETRY_AT_MAX
    result.save(update_fields=["output_json", "retry_at"])
    assert usage() == (1, 0)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("algorithm", ["urls-one-by-one", "urls-all-at-once"])
def test_retry_after_only_blocks_responding_host(crawl, algorithm, cached_abxpkg_lib_dir):
    from datetime import timedelta

    from django.utils import timezone

    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.machine.models import Process
    from archivebox.workers.runner import CrawlRunner, run_crawl

    now = timezone.now()
    deadline = now + timedelta(days=1)
    original = Snapshot.objects.create(crawl=crawl, url="https://maps.cern.ch/", retry_at=deadline)
    ArchiveResult.objects.create(
        snapshot=original,
        process=Process.current(),
        plugin="chrome",
        hook_name="chrome_navigate",
        status="failed",
        start_ts=now,
        retry_at=deadline,
        output_json={"status": 503, "retry_at": deadline.isoformat()},
    )
    blocked = Snapshot.objects.create(crawl=crawl, url="https://maps.cern.ch/map", retry_at=now)
    sibling = Snapshot.objects.create(crawl=crawl, url="https://home.cern.ch/", retry_at=now)
    runner = CrawlRunner(crawl, config_overrides={"CRAWL_ALGORITHM": algorithm})
    try:
        asyncio.run(runner.load())
        assert runner.admit_snapshot
        # Wait for the background sample containing this response before
        # testing admission. Earlier batches can predate this crawl.
        until = time.monotonic() + 10
        while time.monotonic() < until:
            if runner.admit_snapshot("cern.ch", time.time(), authority="maps.cern.ch") == deadline.timestamp():
                break
            time.sleep(0.1)
        else:
            pytest.fail("Admission did not honor the server deadline")
        assert runner.pending([], 2) == [sibling.pk]
        assert runner.pending([sibling.pk], 1) == []
        blocked.refresh_from_db()
        assert blocked.retry_at == deadline
    finally:
        asyncio.run(runner.bus.destroy(clear=False))

    # Another runner can see the same due URL while this network is
    # still cooling down. Reconsider it without starting a crawl browser.
    Snapshot.objects.filter(pk=sibling.pk).update(retry_at=deadline)
    Snapshot.objects.filter(pk=blocked.pk).update(retry_at=now)
    run_crawl(str(crawl.pk), selected_plugins=["chrome"], config_overrides={"CRAWL_ALGORITHM": algorithm}, show_progress=False)
    blocked.refresh_from_db()
    crawl.refresh_from_db()
    assert blocked.retry_at == crawl.retry_at == deadline
    assert crawl.status == "queued"
    assert not Process.objects.filter(pwd__startswith=str(crawl.output_dir), process_type="hook").exists()
