from datetime import datetime, timedelta, timezone

import pytest
from django.test import Client

from archivebox.core.models import Snapshot, SnapshotTag, Tag
from archivebox.crawls.models import Crawl
from archivebox.machine.models import Machine
from archivebox.tests.conftest import ADMIN_TEST_HOST, WEB_TEST_HOST


@pytest.mark.django_db
@pytest.mark.parametrize("mode", ["tags", "domains"])
def test_sidebar_order_stays_scoped_and_consistent_across_pages(admin_client, admin_user, monkeypatch, mode):
    monkeypatch.setattr("archivebox.core.sidebar.SIDEBAR_PAGE_SIZE", 2)
    monkeypatch.setattr("archivebox.core.sidebar.DOMAIN_SIDEBAR_PAGE_SIZE", 2)
    Machine.from_json({"config": {"PUBLIC_INDEX": True}})
    crawl = Crawl.objects.create(created_by=admin_user, urls="https://alpha.com/")
    # Start with exactly the tags whose visibility and order this test checks.
    Tag.objects.all().delete()
    tags = {name: Tag.objects.create(name=name.title()) for name in ("alpha", "gamma", "zebra", "hidden")}
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for i, (name, host, access) in enumerate(
        [
            ("zebra", "zebra.net", "public"),
            ("zebra", "www.zebra.net", "public"),
            ("zebra", "www.zebra.net", "private"),
            ("alpha", "alpha.com", "public"),
            ("hidden", "hidden.org", "unlisted"),
            ("gamma", "gamma.edu", "public"),
            ("hidden", "hidden.org", "private"),
        ],
    ):
        snapshot = Snapshot.objects.create(
            crawl=crawl,
            url=f"https://{host}/{i}",
            timestamp=str(1910000000 + i),
            output_size=(i + 1) * 100,
            created_at=start + timedelta(days=i),
            config={"PERMISSIONS": access},
        )
        SnapshotTag.objects.create(snapshot=snapshot, tag=tags[name])

    def get(browser, host, params):
        path = "/public/sidebar/" if host == WEB_TEST_HOST else "/admin/core/snapshot/sidebar/"
        return browser.get(path, {"sidebar": mode, **params}, HTTP_HOST=host)

    def names(body):
        return [row["name"].split(".")[0].casefold() for row in body["choices"]]

    expected = {
        "count": ["zebra", "hidden", "alpha", "gamma"],
        "name": ["alpha", "gamma", "hidden", "zebra"],
        "newest": ["hidden", "gamma", "alpha", "zebra"],
        "size": ["hidden", "gamma", "zebra", "alpha"],
    }
    for sort, ordered in expected.items():
        params = {} if sort == "count" else {"sidebar_sort": sort}
        first = get(admin_client, ADMIN_TEST_HOST, params).json()
        second = get(admin_client, ADMIN_TEST_HOST, {**params, "cursor": first["next"]}).json()
        assert names(first) + names(second) == ordered
        assert second["next"] == ""
        searched = get(admin_client, ADMIN_TEST_HOST, {**params, "sidebar_q": "a"}).json()
        assert names(searched) == [name for name in ordered if "a" in name][:2]

    public = Client()
    admin_first = get(admin_client, ADMIN_TEST_HOST, {"sidebar_sort": "newest"}).json()
    assert get(public, WEB_TEST_HOST, {"sidebar_sort": "newest", "cursor": admin_first["next"]}).status_code == 400
    assert get(admin_client, ADMIN_TEST_HOST, {"sidebar_sort": "name", "cursor": admin_first["next"]}).status_code == 400
    public_first = get(public, WEB_TEST_HOST, {"sidebar_sort": "newest"}).json()
    public_last = get(public, WEB_TEST_HOST, {"sidebar_sort": "newest", "cursor": public_first["next"]}).json()
    assert names(public_first) + names(public_last) == ["gamma", "alpha", "zebra"]

    loaded = admin_client.get("/admin/core/snapshot/", {"sidebar": mode, "sidebar_sort": "newest"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert loaded.status_code == 200
    assert loaded.context["sidebar_sort"] == "newest"
    assert "sidebar_sort" not in str(loaded.context["sidebar_export_urls"])


@pytest.mark.django_db
@pytest.mark.parametrize("mode", ["personas", "scheduled-crawls"])
def test_object_sidebar_sorts_snapshot_metrics_and_child_pages(rf, admin_user, mode):
    from archivebox.core.sidebar_personas import persona_entries_page
    from archivebox.core.sidebar_schedules import schedule_entries_page
    from archivebox.personas.models import Persona
    from archivebox.crawls.models import CrawlSchedule

    page = persona_entries_page if mode == "personas" else schedule_entries_page
    origins = []
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for index, (name, count, size) in enumerate([("Zulu", 3, 10), ("Alpha", 1, 200), ("Empty", 0, 0)]):
        crawl = Crawl.objects.create(created_by=admin_user, urls=f"https://{name.lower()}.org/", created_at=start + timedelta(days=index))
        if mode == "personas":
            origin = Persona.objects.create(name=name, created_by=admin_user)
            crawl.persona = origin
            crawl.save(update_fields=["persona"])
        else:
            origin = CrawlSchedule.objects.create(
                created_by=admin_user,
                template=crawl,
                label=name,
                schedule="@daily",
                created_at=start + timedelta(days=index),
            )
        origins.append(origin)
        for number in range(count):
            Snapshot.objects.create(
                crawl=crawl,
                url=f"https://{name.lower()}.org/{number}",
                output_size=size,
                created_at=start + timedelta(days=index),
            )
    for sort, expected in [("count", [0, 1, 2]), ("size", [1, 0, 2]), ("newest", [1, 0, 2]), ("name", [1, 2, 0])]:
        request = rf.get("/", {} if sort == "count" else {"sidebar_sort": sort})
        request.user = admin_user
        cursor, entries = None, []
        while True:
            rows, cursor = page(request, term="", parent="", cursor=cursor, limit=1)
            entries.extend(rows)
            if cursor is None:
                break
        assert [row["id"] for row in entries if row["id"] in {str(origin.pk) for origin in origins}] == [
            str(origins[index].pk) for index in expected
        ]
        if mode == "scheduled-crawls":
            parent = origins[0]
            run = Crawl.objects.create(created_by=admin_user, schedule=parent, urls="https://news.ycombinator.com/")
            Snapshot.objects.create(
                crawl=run,
                url=f"https://news.ycombinator.com/{sort}",
                output_size=1000,
                created_at=start + timedelta(days=10),
            )
            children, cursor = page(request, term="", parent=str(parent.pk), cursor=None, limit=1)
            if sort in {"size", "newest"}:
                assert children[0]["id"] == str(run.pk)
            assert cursor is not None
            # Remove this run's metric contribution before testing the next root order.
            run.delete()
