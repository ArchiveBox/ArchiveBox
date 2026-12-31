from datetime import timedelta
from uuid import UUID

import pytest
from django.utils import timezone

from archivebox.core.models import Folder, Snapshot
from archivebox.crawls.models import Crawl
from archivebox.workers.models import RETRY_AT_MAX


pytestmark = pytest.mark.django_db(transaction=True)
URL = "https://publicdomainreview.org/features/entering-the-public-domain/2027/"


@pytest.fixture
def submission(client, api_admin_user, api_headers):
    crawl = Crawl.objects.create(urls=URL, created_by=api_admin_user, tags_str="art", max_depth=1)
    captured = Snapshot.objects.create(crawl=crawl, url=URL, status="sealed", retry_at=None)
    pending = Snapshot.objects.create(crawl=crawl, url="https://emeraldbook.org/news/dec-2526-2/", depth=1)

    def patch(payload, *, status=200):
        response = client.patch(f"/api/v1/crawls/crawl/{crawl.pk}", data=payload, content_type="application/json", **api_headers)
        assert response.status_code == status, response.content
        crawl.refresh_from_db()
        if status == 200:
            assert UUID(response.json()["id"]) == crawl.pk
            assert response.json()["is_paused"] == crawl.is_paused
            if payload.get("delete_existing_snapshots") is not None:
                assert response.json()["delete_existing_snapshots"] == payload["delete_existing_snapshots"]
            assert response.json()["update_existing_snapshots"] == payload.get("update_existing_snapshots", True)
        return response.json()

    return crawl, captured, pending, patch


def test_paused_depth_change_prepares_a_fresh_seed_for_resume(submission):
    crawl, captured, pending, patch = submission
    patch({"action": "pause"})
    response = patch({"max_depth": 2, "retry_at": timezone.now().isoformat()})
    assert response["delete_existing_snapshots"] and crawl.max_depth == 2
    seed = crawl.snapshot_set.get()
    assert seed.pk not in {captured.pk, pending.pk} and seed.url == URL
    assert crawl.is_paused and seed.is_paused and crawl.retry_at == seed.retry_at == RETRY_AT_MAX
    patch({"action": "resume"})
    seed.refresh_from_db()
    assert seed.status == crawl.status == "queued"


def test_sealed_crawl_only_restarts_explicitly(submission):
    crawl, captured, pending, patch = submission
    crawl.cancel()
    patch({"max_depth": 2, "delete_existing_snapshots": False})
    assert crawl.status == "sealed"
    patch({"max_depth": 3, "delete_existing_snapshots": True})
    assert crawl.status == "queued"
    fresh = crawl.snapshot_set.get()
    assert fresh.pk not in {captured.pk, pending.pk} and fresh.url == URL and fresh.status == "queued"


@pytest.mark.parametrize(
    "edit",
    [
        {"max_depth": 5},
        {"persona": "../"},
        {"action": "invalid"},
        {"status": "invalid"},
        {"config": {"DELETE_AFTER": "not a duration"}},
    ],
)
def test_invalid_patch_cannot_delete_snapshots(submission, edit):
    crawl, captured, pending, patch = submission
    patch({"delete_existing_snapshots": True, "persona": "Work", **edit}, status=400)
    assert crawl.status == "queued" and crawl.snapshot_set.count() == 2


def test_mixed_patch_applies_fields_and_one_requested_transition(submission):
    crawl, captured, pending, patch = submission
    from archivebox.personas.models import Persona

    # A capture can start with a public persona. Its explicit crawl permissions
    # must not survive switching to a more restrictive anonymous profile.
    Persona.objects.update_or_create(name="Anonymous", defaults={"config": {"PERMISSIONS": "private"}})
    crawl.config = {**crawl.config, "PERMISSIONS": "public"}
    crawl.save(update_fields=["config"])
    crawl.refresh_from_db()
    assert crawl.permissions == "public"
    folder = Folder.objects.create(name="Reading", created_by=crawl.created_by)
    patch(
        {
            "action": "pause",
            "retry_at": timezone.now().isoformat(),
            "tags": ["books"],
            "label": "Books",
            "persona": "Anonymous",
            "notes": "Reading list",
            "folder_id": str(folder.pk),
            "max_depth": 2,
            "delete_existing_snapshots": True,
        },
    )
    assert crawl.label == "Books" and crawl.notes == "Reading list"
    assert crawl.folder_id == folder.pk and crawl.max_depth == 2 and crawl.is_paused and crawl.retry_at == RETRY_AT_MAX
    seed = crawl.snapshot_set.get()
    assert seed.is_paused and seed.retry_at == RETRY_AT_MAX and seed.pk not in {captured.pk, pending.pk}
    assert seed.permissions == crawl.permissions == "private"
    assert list(seed.tags.values_list("name", flat=True)) == ["books"]
    later = timezone.now() + timedelta(hours=1)
    patch(
        {
            "action": "resume",
            "retry_at": later.isoformat(),
            "max_depth": 3,
            "delete_existing_snapshots": False,
            "tags": ["history"],
            "folder_id": None,
        },
    )
    assert crawl.max_depth == 3 and crawl.tags_str == "history" and crawl.folder_id is None
    assert crawl.status == "queued" and crawl.retry_at == later
    assert crawl.snapshot_set.filter(status="queued", retry_at=later).count() == 1


def test_metadata_patch_preserves_schedule_and_accepts_cancel(submission):
    crawl, captured, pending, patch = submission
    later = timezone.now() + timedelta(hours=1)
    patch({"retry_at": later.isoformat(), "tags": ["books"]})
    pending.refresh_from_db()
    deadline = pending.retry_at
    patch({"tags": ["history"], "folder_id": None, "max_depth": crawl.max_depth})
    pending.refresh_from_db()
    assert pending.retry_at == deadline and crawl.retry_at == later
    patch({"status": "sealed", "tags": ["finished"], "max_depth": 4, "delete_existing_snapshots": False})
    assert crawl.status == "sealed" and crawl.tags_str == "finished" and crawl.max_depth == 4
    assert list(captured.tags.values_list("name", flat=True)) == ["finished"]


def test_queued_settings_with_retry_time_and_restart(submission):
    crawl, captured, pending, patch = submission
    later = timezone.now() + timedelta(hours=1)
    patch({"status": "queued", "retry_at": later.isoformat(), "max_depth": 3, "tags": ["books"], "delete_existing_snapshots": True})
    assert crawl.status == "queued" and crawl.retry_at == later
    assert crawl.snapshot_set.filter(status="queued", retry_at=later).count() == 1


def test_unknown_patch_fields_are_ignored_for_newer_clients(submission):
    crawl, captured, _, patch = submission
    patch({"future_option": True})
    assert crawl.max_depth == 1 and crawl.status == "queued"
    patch({"action": "pause", "future_option": True})
    patch({"max_depth": 3, "delete_existing_snapshots": False, "future_option": {"enabled": True}})
    captured.refresh_from_db()
    assert crawl.max_depth == 3 and crawl.is_paused
    assert captured.status == "sealed"


def test_forced_refresh_of_same_persona_replaces_only_this_submission(submission):
    from archivebox.workers.runner import CrawlRunner

    crawl, captured, pending, patch = submission
    other = Crawl.objects.create(urls=URL, created_by=crawl.created_by)
    original = Snapshot.objects.create(crawl=other, url=URL)
    child = Snapshot.objects.create(crawl=other, url=pending.url)
    patch({"action": "pause"})
    # Retention and forced replacement must work independently of whether
    # the persona name changed. Another crawl owns the same URLs.
    patch({"persona": "Work", "delete_existing_snapshots": False, "retry_at": timezone.now().isoformat()})
    assert crawl.is_paused and crawl.retry_at == RETRY_AT_MAX
    captured.refresh_from_db()
    pending.refresh_from_db()
    assert captured.status == "sealed" and pending.is_paused
    assert not patch({"persona": "Work", "max_depth": 1})["delete_existing_snapshots"]
    assert crawl.snapshot_set.get(url=URL).pk == captured.pk
    patch({"persona": "Work", "delete_existing_snapshots": True})
    assert crawl.is_paused and crawl.snapshot_set.get().is_paused
    assert "_RESTART" not in crawl.config
    patch({"action": "resume"})
    runner = CrawlRunner(crawl)
    runner.create_initial_snapshots()
    fresh = crawl.snapshot_set.get(url=URL)
    assert fresh.pk not in {captured.pk, original.pk}
    assert fresh.status == "queued"
    assert fresh.crawl.persona.name == "Work"
    assert not crawl.create_discovered_snapshots(fresh, [{"url": child.url}], depth=1)
    assert crawl.snapshot_set.count() == 1
    assert set(other.snapshot_set.values_list("pk", flat=True)) == {original.pk, child.pk}


def test_explicit_start_resumes_paused_children_without_replacing_them(submission):
    crawl, captured, pending, patch = submission
    options = {"status": "started", "delete_existing_snapshots": None, "update_existing_snapshots": True}
    patch({"status": "paused"})
    assert crawl.is_paused
    response = patch({**options, "tags": ["books"], "max_depth": 1})
    assert not response["delete_existing_snapshots"]
    pending.refresh_from_db()
    assert crawl.status == pending.status == "queued"
    captured.refresh_from_db()
    assert captured.status == "sealed" and list(captured.tags.values_list("name", flat=True)) == ["books"]


def test_started_tag_edit_keeps_live_crawl_lease(submission):
    crawl, captured, pending, patch = submission
    deadline = timezone.now() + timedelta(minutes=3)
    crawl.update_and_requeue(status="started", retry_at=deadline)
    patch({"status": "started", "tags": ["books"], "delete_existing_snapshots": None, "update_existing_snapshots": True})
    assert crawl.status == "started" and crawl.retry_at == deadline
    captured.refresh_from_db()
    assert captured.status == "sealed"


@pytest.mark.parametrize("propagate", [False, True])
def test_existing_snapshot_metadata_is_optional(submission, propagate):
    crawl, captured, pending, patch = submission
    folder = Folder.objects.create(name="Books", created_by=crawl.created_by)
    original_permissions = captured.permissions
    response = patch(
        {
            "tags": ["history"],
            "folder_id": str(folder.pk),
            "config": {"PERMISSIONS": "private", "DELETE_AFTER": "7d"},
            "update_existing_snapshots": propagate,
        },
    )
    assert not response["delete_existing_snapshots"]
    assert crawl.config["PERMISSIONS"] == "private" and crawl.delete_at == crawl.created_at + timedelta(days=7)
    captured.refresh_from_db()
    assert captured.status == "sealed"
    assert set(captured.tags.values_list("name", flat=True)) == ({"history"} if propagate else {"art"})
    assert set(pending.tags.values_list("name", flat=True)) == ({"history"} if propagate else {"art"})
    assert captured.folder_id == (folder.pk if propagate else None)
    assert captured.permissions == ("private" if propagate else original_permissions)
    assert captured.delete_at == (captured.created_at + timedelta(days=7) if propagate else None)
    future = Snapshot.objects.create(crawl=crawl, url="https://yespress.io/netbsd")
    assert future.folder_id == folder.pk and set(future.tags.values_list("name", flat=True)) == {"history"}
    if propagate:
        patch({"tags_str": ""})
        assert not crawl.tags_str and not crawl.snapshot_set.filter(tags__isnull=False).exists()
