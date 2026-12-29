"""Visibility and stable pagination using the existing chronological indexes."""

from datetime import timedelta

import pytest
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from archivebox.core.models import Snapshot
from archivebox.tests.conftest import ADMIN_TEST_HOST, WEB_TEST_HOST, set_machine_config

pytestmark = pytest.mark.django_db


@override_settings(PUBLIC_INDEX=True)
@pytest.mark.parametrize("public_count", [0, 12])
def test_public_pages_preserve_timestamp_ties_and_sparse_visibility(client, crawl, public_count):
    set_machine_config(SNAPSHOTS_PER_PAGE=5)
    now = timezone.now()
    Snapshot.objects.bulk_create(
        [
            Snapshot(
                url=f"https://www.python.org/{index}",
                timestamp=str(1900900000 + index),
                bookmarked_at=now,
                created_at=now,
                crawl=crawl,
                config={"PERMISSIONS": "private" if index % 2 else "unlisted"},
            )
            for index in range(100)
        ],
    )
    public = Snapshot.objects.bulk_create(
        [
            Snapshot(
                url=f"https://docs.python.org/{index}",
                timestamp=str(1900910000 + index),
                bookmarked_at=now - timedelta(days=1),
                created_at=now - timedelta(hours=index % 2),
                crawl=crawl,
                config={"PERMISSIONS": "public"},
            )
            for index in range(public_count)
        ],
    )
    expected = sorted(public, key=lambda row: (row.created_at, row.pk), reverse=True)
    found = []
    pages = max(1, (public_count + 4) // 5)
    response = None
    for page in range(1, pages + 1):
        with CaptureQueriesContext(connection) as queries:
            response = client.get("/public/", {"page": page}, HTTP_HOST=WEB_TEST_HOST)
        assert response.status_code == 200
        rows = response.context["object_list"]
        assert [row.pk for row in rows] == [row.pk for row in expected[(page - 1) * 5 : page * 5]]
        assert all(row.permissions == "public" for row in rows)
        assert response.context["page_obj"].has_next() == (page < pages)
        assert not any("COUNT(" in query["sql"].upper() and "core_snapshot" in query["sql"] for query in queries)
        found.extend(row.pk for row in rows)
    assert len(found) == len(set(found)) == public_count
    assert response is not None
    assert response.context["public_snapshot_count"] == public_count
    assert client.get("/public/", {"page": pages + 1}, HTTP_HOST=WEB_TEST_HOST).status_code == 404


@override_settings(PUBLIC_INDEX=True)
def test_public_index_removes_pending_deletions_before_paging(client, crawl, admin_user):
    set_machine_config(SNAPSHOTS_PER_PAGE=1)
    visible = Snapshot.objects.create(crawl=crawl, url="https://www.python.org/", config={"PERMISSIONS": "public"})
    removing = Snapshot.objects.create(crawl=crawl, url="https://docs.python.org/3/", config={"PERMISSIONS": "public"})
    removing.save_tags(["Python docs"])
    client.force_login(admin_user)
    response = client.post(
        "/admin/core/snapshot/",
        {"action": "delete_snapshots", "_selected_action": [str(removing.pk)]},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 302
    assert str(removing.pk).encode() in client.get("/admin/core/snapshot/", HTTP_HOST=ADMIN_TEST_HOST).content
    client.logout()
    removing.refresh_from_db()
    assert removing.status == Snapshot.DELETING_STATE
    for params in ({}, {"domain": "*.python.org"}, {"q": "python.org", "search_mode": "url"}):
        response = client.get("/public/", params, HTTP_HOST=WEB_TEST_HOST)
        assert response.status_code == 200
        assert response.context["object_list"] == [visible]
        assert response.context["public_snapshot_count"] == 1
        assert not response.context["page_obj"].has_next()
        assert removing.url.encode() not in response.content
    for operator in ("url", "tags"):
        params = {"operator": operator, "search_url": "/public/"}
        values = client.get("/public/search-suggestions/", params, HTTP_HOST=WEB_TEST_HOST).json()["values"]
        assert values == ([visible.url] if operator == "url" else list(visible.tags.order_by("name").values_list("name", flat=True)))
    assert client.get("/public/", {"page": 2}, HTTP_HOST=WEB_TEST_HOST).status_code == 404
