"""Crawl dates in the library use the crawl's local creation time."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.urls import reverse
from django.utils import timezone

from archivebox.exports.queryset import get_export_queryset
from archivebox.core.models import Snapshot
from archivebox.crawls.models import Crawl
from archivebox.tests.conftest import ADMIN_TEST_HOST
from archivebox.tests.test_snapshot_exports import exported_ids


@pytest.mark.django_db
@pytest.mark.parametrize("zone", [ZoneInfo("America/Los_Angeles"), timezone.get_fixed_timezone(-480)])
def test_crawl_sidebar_dates_and_snapshot_membership(admin_user, admin_client, zone):
    midnight = datetime(2026, 1, 1, tzinfo=zone)
    crawls = [
        Crawl.objects.create(created_by=admin_user, created_at=created, label=label, urls=url)
        for created, label, url in (
            (midnight - timedelta(seconds=1), "Crawl: Python", "https://www.python.org/"),
            (midnight, "Crawl of Django", "https://www.djangoproject.com/"),
            (midnight + timedelta(days=2), "user@host $ archivebox add", "https://news.ycombinator.com/"),
            (midnight + timedelta(days=60), "", "https://lobste.rs/"),
        )
    ]
    snapshots = [Snapshot.objects.create(crawl=crawl, url=crawl.urls) for crawl in crawls[:3]]
    path = reverse("admin:core_snapshot_changelist")

    def choices(parent):
        response = admin_client.get(reverse("admin-sidebar"), {"sidebar": "crawls", "parent": parent}, HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 200
        return [(item["id"], item["name"]) for item in response.json()["choices"]]

    with timezone.override(zone):
        assert choices("") == [("2026", "2026"), ("2025", "2025")]
        assert choices("2026") == [("2026-03", "03"), ("2026-01", "01")]
        assert choices("2026-01") == [("2026-01-03", "03"), ("2026-01-01", "01")]
        assert choices("2026-02") == []
        assert choices("2026-01-03") == [(str(crawls[2].pk), "news.ycombinator.com")]
        assert choices("2026-01-01") == [(str(crawls[1].pk), "Django")]
        assert choices("2025-12-31") == [(str(crawls[0].pk), "Python")]
        # The worker runs in the server timezone, outside this request.
        archive = admin_client.get(path + "export.wacz", {"crawl_date": "2026-01-01"}, HTTP_HOST=ADMIN_TEST_HOST)
        assert archive.status_code == 200
        with timezone.override("UTC"):
            selection = get_export_queryset(archive.json()["query"], public_only=False, user=admin_user)
            assert list(selection.values_list("pk", flat=True)) == [snapshots[1].pk]
        for date, selected in (("2025", [0]), ("2026-01", [1, 2]), ("2026-01-01", [1]), ("2026-02-30", [])):
            params = {"sidebar": "crawls", "crawl_date": date, "crawl_date_label": date.split("-")[-1]}
            ids = {str(snapshots[i].pk) for i in selected}
            for route in (path, reverse("admin:grid")):
                response = admin_client.get(route, params, HTTP_HOST=ADMIN_TEST_HOST)
                assert response.status_code == 200
                assert {str(row.pk) for row in response.context["cl"].result_list} == ids
            export = admin_client.get(path + "export.csv", params, HTTP_HOST=ADMIN_TEST_HOST)
            assert export.status_code == 200
            assert exported_ids(export, "csv") == ids


@pytest.mark.django_db(transaction=True)
def test_crawl_sidebar_pages_and_permissions(admin_user, django_user_model, client):
    from django.contrib.auth.models import Permission

    staff = django_user_model.objects.create_user(username="crawl-reader", is_staff=True)
    staff.user_permissions.add(Permission.objects.get(codename="view_snapshot"))
    client.force_login(staff)
    sidebar = reverse("admin-sidebar")
    path = reverse("admin:core_snapshot_changelist")
    day = timezone.localdate().isoformat()
    params = {"sidebar": "crawls", "parent": day}
    assert client.get(sidebar, params, HTTP_HOST=ADMIN_TEST_HOST).status_code == 400
    assert client.get(path, {"crawl_date": day}, HTTP_HOST=ADMIN_TEST_HOST).status_code == 403
    staff.user_permissions.add(Permission.objects.get(codename="view_crawl"))
    now = timezone.now()
    crawls = Crawl.objects.bulk_create(
        [Crawl(created_by=admin_user, created_at=now, label=f"Crawl: Reading {i:02d}", urls="https://lobste.rs/") for i in range(53)],
    )

    assert client.get(sidebar, params, HTTP_HOST=ADMIN_TEST_HOST).json()["choices"] == []
    from archivebox.cli.archivebox_crawl import transfer_owner_cmd
    from archivebox.machine.models import Process
    from archivebox.workers.filesystem_background_jobs import TRANSFER_WORKER_TYPE

    # A queued transfer cannot grant access until the worker has moved
    # the archive. Exercise both sides of that boundary before paginating.
    Process.current()
    Crawl.objects.filter(pk__in=[row.pk for row in crawls]).update(created_by=staff)
    assert client.get(sidebar, params, HTTP_HOST=ADMIN_TEST_HOST).json()["choices"] == []
    jobs = list(Process.objects.filter(worker_type=TRANSFER_WORKER_TYPE, status="queued"))
    assert len(jobs) == len(crawls)
    for job in jobs:
        transfer_owner_cmd.main(args=[*job.cmd[2:], "--process-id", str(job.pk)], standalone_mode=False)
        job.refresh_from_db()
        assert job.exit_code == 0
    selected = str(crawls[-1].pk)
    params.update(sidebar_sort="name", crawl=selected)
    page = client.get(sidebar, params, HTTP_HOST=ADMIN_TEST_HOST).json()
    assert "View" in page["html"] and "Delete Crawl" not in page["html"]
    assert "rss_public" not in page["html"]
    assert page["choices"][-1] == {"id": selected, "name": "Reading 52"}
    second = client.get(sidebar, {**params, "cursor": page["next"]}, HTTP_HOST=ADMIN_TEST_HOST).json()
    assert second["next"] == ""
    ids = [item["id"] for item in page["choices"] + second["choices"]]
    assert len(ids) == len(set(ids)) == len(crawls)
    assert client.get(path, {"crawl": selected}, HTTP_HOST=ADMIN_TEST_HOST).status_code == 200
    assert client.get(path, {"crawl_schedule": selected}, HTTP_HOST=ADMIN_TEST_HOST).status_code == 403
