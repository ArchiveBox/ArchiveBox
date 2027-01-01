# ci-runner: hosted
# ci-workers: 1
# Measure one server's RSS at a time. On the shared host Uvicorn startup
# alone exceeded the readiness budget during other crawls.
"""Snapshot lookups must not duplicate a crawl's intake for every candidate."""

from archivebox.tests import user_manager
import sys
import threading
from datetime import timedelta

import django
import psutil
import pytest
import requests
from django.utils import timezone

from archivebox.core.models import Snapshot
from archivebox.core.routes_util import get_snapshot_host
from archivebox.crawls.models import Crawl
from archivebox.tests.test_orm_helpers import use_archivebox_db


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("route", ["original-domain", "owner-domain", "owner-date-domain", "legacy-timestamp", "legacy-domain"])
def test_snapshot_candidates_do_not_duplicate_crawl_intake(archivebox_daemon_server, route):
    server = archivebox_daemon_server(SEARCH_BACKEND_ENGINE="sqlite", BASE_URL="http://archivebox.localhost")
    state = server.wait_for_workers(("worker_uvicorn",))
    worker = psutil.Process(state["worker_uvicorn"]["pid"])
    saved = b"The newest public capture, not the newer private capture.\n"
    with use_archivebox_db(server.data_dir):
        owner_user = user_manager().create_user(username="snapshot-memory-owner")
        crawl = Crawl.objects.create(urls="https://news.ycombinator.com/", created_by=owner_user, status="sealed", retry_at=None)
        bookmarked_at = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
        # Different domains exercise the owner alias's Python-side filtering.
        # The original-domain view still has 128 matching candidates to examine.
        snapshots = [
            Snapshot(
                crawl=crawl,
                url=f"https://{'news.ycombinator.com' if index < 128 else 'www.djangoproject.com'}/item/{index}",
                timestamp=str(1700000000 + index),
                bookmarked_at=bookmarked_at + timedelta(seconds=index),
                status="sealed",
                retry_at=None,
                config={"PERMISSIONS": "public"},
            )
            for index in range(160)
        ]
        Snapshot.objects.bulk_create(snapshots)
        selected = snapshots[127]
        private = Snapshot.objects.create(
            crawl=crawl,
            url="https://news.ycombinator.com/private",
            timestamp="1700001000",
            bookmarked_at=bookmarked_at + timedelta(seconds=1000),
            status="sealed",
            retry_at=None,
            config={"PERMISSIONS": "private"},
        )
        for snapshot, content in ((selected, saved), (private, b"Private capture must not be selected.\n")):
            payload = snapshot.output_dir / "responses" / "news.ycombinator.com" / "probe.txt"
            payload.parent.mkdir(parents=True)
            payload.write_bytes(content)
        owner = "web" if crawl.created_by.username == "system" else crawl.created_by.username
        snapshot_host = get_snapshot_host(str(selected.id), overrides={"BASE_URL": "http://archivebox.localhost"})
        output_path = "/responses/news.ycombinator.com/probe.txt"
        if route.startswith("legacy-"):
            path = "/archive/170000" if route == "legacy-timestamp" else "/archive/news.ycombinator.com"
            expected_location = None
        elif route == "original-domain":
            path = "/original/news.ycombinator.com/probe.txt"
            expected_location = f"http://{snapshot_host}{output_path}"
        else:
            date_prefix = f"{bookmarked_at:%Y%m%d}/" if route == "owner-date-domain" else ""
            path = f"/{owner}/{date_prefix}news.ycombinator.com"
            expected_location = f"/{selected.archive_path_from_db}"
        crawl_id = crawl.id

    def assert_lookup_response(response):
        if expected_location is None:
            assert response.status_code == 404, response.text
            assert "Multiple Snapshots" in response.text
            expected = snapshots if route == "legacy-timestamp" else snapshots[:128]
            for candidate in expected:
                assert candidate.url in response.text
            assert private.url not in response.text
        else:
            assert response.status_code == 302, response.text
            assert response.headers["Location"] == expected_location

    base = f"http://127.0.0.1:{server.port}"
    with requests.Session() as client:
        client.trust_env = False
        # Warm imports, database connections, and the same query before changing
        # only the irrelevant intake text. The captured response stays tiny.
        for _ in range(2):
            response = client.get(base + path, headers={"Host": "web.archivebox.localhost"}, allow_redirects=False, timeout=30)
            assert_lookup_response(response)
        snapshot_response = client.get(base + output_path, headers={"Host": snapshot_host}, timeout=30)
        assert snapshot_response.status_code == 200
        assert snapshot_response.content == saved

        line = "https://intake.example/" + "a" * 40 + "\n"
        intake = line * (1024 * 1024 // len(line))
        with use_archivebox_db(server.data_dir):
            assert Crawl.objects.filter(pk=crawl_id).update(urls=intake) == 1

        baseline = worker.memory_info().rss
        samples = [baseline]
        stopped = threading.Event()

        def sample_rss():
            while not stopped.wait(0.005):
                samples.append(worker.memory_info().rss)

        sampler = threading.Thread(target=sample_rss)
        sampler.start()
        try:
            response = client.get(base + path, headers={"Host": "web.archivebox.localhost"}, allow_redirects=False, timeout=30)
            samples.append(worker.memory_info().rss)
        finally:
            stopped.set()
            sampler.join(timeout=5)
        assert not sampler.is_alive()
        assert_lookup_response(response)
        growth = max(samples) - baseline
        print(f"{route}: Python={sys.version.split()[0]} Django={django.get_version()} intake={len(intake)} RSS growth={growth}")
        # 128-160 copies would exceed 128 MiB. Allow 32 MiB for normal request
        # work, while keeping snapshot queries independent of crawl intake size.
        assert growth < 32 * 1024 * 1024
        health = client.get(base + "/health/", timeout=5)
        assert health.status_code == 200
        assert health.content == b"OK"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("domain", ["news.ycombinator.com", "absent.example"])
def test_owner_domain_lookup_keeps_large_history_bounded(archivebox_daemon_server, domain):
    server = archivebox_daemon_server(SEARCH_BACKEND_ENGINE="sqlite", BASE_URL="http://archivebox.localhost")
    worker = psutil.Process(server.wait_for_workers(("worker_uvicorn",))["worker_uvicorn"]["pid"])
    with use_archivebox_db(server.data_dir):
        owner = user_manager().create_user(username="large-history-owner")
        crawl = Crawl.objects.create(created_by=owner, urls="https://news.ycombinator.com/", status="sealed", retry_at=None)
        selected = Snapshot.objects.create(
            crawl=crawl,
            url="https://news.ycombinator.com/newest",
            timestamp="1700000000",
            bookmarked_at=timezone.now(),
            status="sealed",
            retry_at=None,
            config={"PERMISSIONS": "public"},
        )
        expected_location = f"/{selected.archive_path_from_db}"
        crawl_id = crawl.id
        older = selected.bookmarked_at - timedelta(days=1)

    with requests.Session() as client:
        client.trust_env = False
        url = f"http://127.0.0.1:{server.port}/large-history-owner/{domain}"
        headers = {"Host": "web.archivebox.localhost"}
        response = client.get(url, headers=headers, allow_redirects=False, timeout=30)
        assert response.status_code == 302
        assert response.headers["Location"] == expected_location
        with use_archivebox_db(server.data_dir):
            Snapshot.objects.bulk_create(
                [
                    Snapshot(
                        crawl_id=crawl_id,
                        url=f"https://1.1.1.1/item/{index}",
                        timestamp=str(1700000001 + index),
                        bookmarked_at=older,
                        status="sealed",
                        retry_at=None,
                        config={"PERMISSIONS": "public"},
                    )
                    for index in range(12000)
                ],
            )
        baseline = worker.memory_info().rss
        samples = [baseline]
        stopped = threading.Event()

        def sample_rss():
            while not stopped.wait(0.005):
                samples.append(worker.memory_info().rss)

        sampler = threading.Thread(target=sample_rss)
        sampler.start()
        try:
            response = client.get(url, headers=headers, allow_redirects=False, timeout=30)
            samples.append(worker.memory_info().rss)
        finally:
            stopped.set()
            sampler.join(timeout=5)
        assert not sampler.is_alive()
        assert response.status_code == 302
        assert response.headers["Location"] == expected_location
        growth = max(samples) - baseline
        print(f"{domain}: 12001 snapshots RSS growth={growth}")
        assert growth < 32 * 1024 * 1024
