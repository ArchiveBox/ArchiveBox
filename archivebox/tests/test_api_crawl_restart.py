import json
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


def test_retained_plugin_edit_drains_the_previous_runner_without_reclaiming_its_work(submission):
    from asgiref.sync import async_to_sync
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from archivebox.workers.runner import CrawlRunner

    crawl, captured, pending, patch = submission
    deadline = timezone.now() + timedelta(minutes=3)
    crawl.update_and_requeue(status="started", retry_at=deadline)
    pending.update_and_requeue(status="started", retry_at=deadline)
    paused = Snapshot.objects.create(
        crawl=crawl,
        url="https://news.ycombinator.com/item?id=18728546",
        status="paused",
        retry_at=RETRY_AT_MAX,
    )
    runner = CrawlRunner(Crawl.objects.get(pk=crawl.pk), show_progress=False)
    edit = {
        "config": {"WGET_ENABLED": False, "CHROME_MHTML_ENABLED": False, "SINGLEFILE_ENABLED": False},
        "delete_existing_snapshots": False,
    }
    with CaptureQueriesContext(connection) as queries:
        result = patch(edit)
    assert result["status"] == "queued"
    pending.refresh_from_db()
    paused.refresh_from_db()
    assert pending.status == "started" and pending.retry_at == deadline
    assert paused.is_paused and paused.retry_at == RETRY_AT_MAX
    assert not any(q["sql"].startswith('UPDATE "core_snapshot"') for q in queries)
    assert crawl.snapshot_set.get(pk=captured.pk).status == "sealed"
    selection = set(crawl.config["PLUGINS"].split(","))
    assert selection.isdisjoint({"wget", "singlefile", "chrome_mhtml"})
    assert {"archivewebpage", "dom", "responses"} <= selection
    for refresh in (False, True, True):
        assert async_to_sync(runner.admission_stopped)(refresh_config=refresh)
    assert not async_to_sync(runner.cancelled)()
    async_to_sync(runner.bus.destroy)()
    successor = CrawlRunner(crawl, show_progress=False)
    assert not async_to_sync(successor.admission_stopped)()
    async_to_sync(successor.bus.destroy)()
    assert patch(edit)["modified_at"] == result["modified_at"]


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


def test_repeating_plugin_flags_after_persona_edit_preserves_captures(submission):
    crawl, captured, pending, patch = submission
    patch({"persona": "Anonymous", "delete_existing_snapshots": False})
    flags = {"WGET_ENABLED": False, "SINGLEFILE_ENABLED": False}
    patch({"config": flags, "delete_existing_snapshots": False})
    frozen = crawl.config.copy()
    persona = crawl.persona
    persona.config = {**persona.config, "CRAWL_MAX_URLS": frozen["CRAWL_MAX_URLS"] + 1}
    persona.save()
    assert not patch({"config": flags})["delete_existing_snapshots"]
    assert crawl.config == frozen
    assert set(crawl.snapshot_set.values_list("pk", flat=True)) == {captured.pk, pending.pk}


def test_retained_plugin_edit_preserves_shared_visibility(submission):
    crawl, captured, pending, patch = submission
    patch({"persona": "Anonymous", "delete_existing_snapshots": False})
    persona = crawl.persona
    persona.config = {**persona.config, "PERMISSIONS": "unlisted"}
    persona.save()
    crawl.config = {**crawl.config, "PERMISSIONS": "public"}
    crawl.save(update_fields=["config"])
    patch({"config": {"WGET_ENABLED": False}, "delete_existing_snapshots": False})
    assert crawl.permissions == "public"
    assert set(crawl.snapshot_set.values_list("pk", flat=True)) == {captured.pk, pending.pk}


def test_sealed_crawl_only_restarts_explicitly(submission):
    crawl, captured, pending, patch = submission
    crawl.cancel()
    patch({"max_depth": 2, "delete_existing_snapshots": False})
    assert crawl.status == "sealed"
    patch({"max_depth": 3, "delete_existing_snapshots": True})
    assert crawl.status == "queued"
    fresh = crawl.snapshot_set.get()
    assert fresh.pk not in {captured.pk, pending.pk} and fresh.url == URL and fresh.status == "queued"

    crawl.cancel()
    patch({"status": "paused", "config": {"CRAWL_MAX_URLS": 25}})
    assert crawl.is_paused and crawl.retry_at == RETRY_AT_MAX
    seed = crawl.snapshot_set.get()
    assert seed.pk != fresh.pk and seed.is_paused and seed.url == URL


@pytest.mark.parametrize(
    "edit",
    [
        {"max_depth": 5},
        {"persona": "../"},
        {"action": "invalid"},
        {"status": "invalid"},
        {"config": {"DELETE_AFTER": "not a duration"}},
        {"config": {"CRAWL_MAX_URLS": -1}},
        {"config": {"CRAWL_MAX_SIZE": -1}},
        {"config": {"PLUGINS": "archivewebpage,not_a_plugin"}},
    ],
)
def test_invalid_patch_cannot_delete_snapshots(submission, edit):
    crawl, captured, pending, patch = submission
    from archivebox.personas.models import Persona

    before = set(Persona.objects.values_list("pk", flat=True))
    patch({"delete_existing_snapshots": True, "persona": "Work", **edit}, status=400)
    assert set(Persona.objects.values_list("pk", flat=True)) == before
    assert crawl.status == "queued" and crawl.snapshot_set.count() == 2


def test_persona_change_replaces_inherited_url_filters(submission):
    from archivebox.config.url_presets import url_presets
    from archivebox.personas.models import Persona

    crawl, _, _, patch = submission
    exclusions = [f"preset:{key}" for key in url_presets()["defaultExclusions"]]
    Persona.objects.update_or_create(name="Work", defaults={"config": {"URL_DENYLIST": ""}})
    patch({"persona": "Work"})
    assert not crawl.get_url_denylist()
    patch({"persona": "Anonymous"})
    assert crawl.get_url_denylist() == exclusions
    assert crawl.url_passes_filters(URL)
    assert not crawl.url_passes_filters("https://mail.google.com/mail/u/0/", depth=1)
    assert not crawl.url_passes_filters("https://github.com/login")

    patch({"persona": "Default"})
    assert crawl.get_url_denylist() == exclusions
    patch({"persona": "Work"})
    assert crawl.url_passes_filters("https://mail.google.com/mail/u/0/", depth=1)
    patch({"persona": "Anonymous", "config": {"URL_DENYLIST": ""}})
    assert not crawl.get_url_denylist()
    patch({"persona": "Anonymous", "config": {"URL_DENYLIST": "preset:banking"}})
    patch({"persona": "Default"})
    assert crawl.get_url_denylist() == ["preset:banking"]


def test_persona_restart_rebuilds_capture_settings_and_state(submission):
    from archivebox.config.common import get_config
    from archivebox.personas.models import Persona

    crawl, captured, pending, patch = submission
    work = Persona.get_or_create_named("Work")
    work.config = {
        "USER_AGENT": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
        "CRAWL_MAX_URLS": 42,
        "CRAWL_MAX_CONCURRENT_SNAPSHOTS": 2,
        "DELETE_AFTER": "7d",
        "PLUGINS": "wget",
        "PERMISSIONS": "private",
    }
    work.save()
    patch({"config": {"TIMEOUT": 45}, "delete_existing_snapshots": False})
    Crawl.objects.filter(pk=crawl.pk).update(num_uses_succeeded=2, num_uses_failed=1)
    restarted = timezone.now()
    result = patch({"persona": work.name, "config": {"SNAPSHOT_MAX_SIZE": 1048576}})
    assert result["delete_existing_snapshots"]
    fresh = Crawl.objects.create(
        urls=URL,
        created_by=crawl.created_by,
        persona=work,
        config={"TIMEOUT": 45, "SNAPSHOT_MAX_SIZE": 1048576},
    )
    assert crawl.config == fresh.config
    assert crawl.num_uses_succeeded == crawl.num_uses_failed == 0
    assert restarted + timedelta(days=7) <= crawl.delete_at <= timezone.now() + timedelta(days=7)
    seed = crawl.snapshot_set.get()
    assert seed.pk not in {captured.pk, pending.pk}
    assert seed.delete_at == seed.created_at + timedelta(days=7)
    assert seed.permissions == "private"
    runtime = get_config(snapshot=seed)
    assert work.config is not None
    assert runtime.USER_AGENT == work.config["USER_AGENT"]
    assert runtime.CRAWL_MAX_URLS == 42 and runtime.TIMEOUT == 45

    # Switching away must also remove inherited keys that have no value
    # under the next persona. A new profile cannot make this crawl public.
    patch({"persona": "Default"})
    assert crawl.permissions == "private"
    assert crawl.delete_at is None
    assert crawl.config["TIMEOUT"] == 45 and crawl.config["SNAPSHOT_MAX_SIZE"] == 1048576
    assert crawl.config["USER_AGENT"] != work.config["USER_AGENT"]
    assert crawl.config["PLUGINS"] != work.config["PLUGINS"]
    assert not Snapshot.objects.filter(pk=seed.pk).exists()


def test_restart_before_first_capture_uses_current_persona_limits(client, api_admin_user, api_headers):
    from archivebox.personas.models import Persona

    persona = Persona.get_or_create_named("Work")
    persona.config = {"CRAWL_MAX_URLS": 25, "CRAWL_TIMEOUT": 3600, "SNAPSHOT_MAX_SIZE": 1048576, "CRAWL_MAX_SIZE": 10485760}
    persona.save()
    # Omission inherits the persona. Explicit zero means unlimited, and an
    # explicit limit can happen to equal the current persona default.
    payload = {"urls": [URL], "persona": persona.name, "crawl_timeout": 0, "snapshot_max_size": 1048576}
    response = client.post("/api/v1/cli/add", data=payload, content_type="application/json", **api_headers)
    assert response.status_code == 200, response.content
    crawl = Crawl.objects.get(pk=response.json()["result"]["crawl_id"])
    assert crawl.config["CRAWL_MAX_URLS"] == 25 and crawl.config["CRAWL_MAX_SIZE"] == 10485760
    assert crawl.config["CRAWL_TIMEOUT"] == 0
    assert persona.config is not None
    persona.config.update(CRAWL_MAX_URLS=50, SNAPSHOT_MAX_SIZE=2097152, CRAWL_TIMEOUT=7200)
    persona.save()
    response = client.patch(
        f"/api/v1/crawls/crawl/{crawl.pk}",
        data={"delete_existing_snapshots": True},
        content_type="application/json",
        **api_headers,
    )
    assert response.status_code == 200, response.content
    crawl.refresh_from_db()
    assert crawl.config["CRAWL_MAX_URLS"] == 50 and crawl.config["CRAWL_MAX_SIZE"] == 10485760
    assert crawl.config["CRAWL_TIMEOUT"] == 0 and crawl.config["SNAPSHOT_MAX_SIZE"] == 1048576
    assert crawl.snapshot_set.get().url == URL


def test_capture_config_restarts_once_and_replaces_derived_values(submission):
    crawl, captured, pending, patch = submission
    edit = {"config": {"TIMEOUT": 75, "CRAWL_MAX_URLS": 8}}
    assert patch(edit)["delete_existing_snapshots"]
    first = crawl.snapshot_set.get()
    assert first.pk not in {captured.pk, pending.pk}
    assert not patch(edit)["delete_existing_snapshots"]
    assert crawl.snapshot_set.get().pk == first.pk
    assert patch({"config": {"TIMEOUT": 90}})["delete_existing_snapshots"]
    assert crawl.snapshot_set.get().pk != first.pk
    fresh = Crawl.objects.create(urls=URL, created_by=crawl.created_by, config={"TIMEOUT": 90, "CRAWL_MAX_URLS": 8})
    assert crawl.config == fresh.config


def test_non_capture_settings_cannot_restart_after_persona_defaults_change(submission):
    crawl, _, _, patch = submission
    patch({"persona": "Default"})
    seed = crawl.snapshot_set.get()
    persona = crawl.persona
    original = crawl.config["CRAWL_MAX_URLS"]
    persona.config = {**persona.config, "CRAWL_MAX_URLS": 25}
    persona.save()
    result = patch({"config": {"DEBUG": True, "SECRET_KEY": "********", "CRAWL_MAX_URLS": original}})
    assert not result["delete_existing_snapshots"]
    assert crawl.snapshot_set.get().pk == seed.pk
    assert crawl.config["CRAWL_MAX_URLS"] == original
    patch({"persona": persona.name, "delete_existing_snapshots": True})
    assert crawl.snapshot_set.get().pk != seed.pk
    assert crawl.config["CRAWL_MAX_URLS"] == 25


def test_restart_keeps_crawl_filters_saved_in_admin(submission, admin_client):
    crawl, _, _, patch = submission
    patch({"persona": "Default"})
    response = admin_client.post(
        crawl.admin_change_url,
        {
            "status": crawl.status,
            "max_depth": crawl.max_depth,
            "config": json.dumps(crawl.config),
            "persona": str(crawl.persona_id),
            "urls": crawl.urls,
            "url_filters_denylist": "preset:banking",
            "url_filters_allowlist": "",
            "_continue": "Save",
        },
        HTTP_HOST="admin.archivebox.localhost:5797",
    )
    assert response.status_code == 302
    crawl.refresh_from_db()
    assert crawl.get_url_denylist() == ["preset:banking"]
    patch({"max_depth": 2})
    assert crawl.get_url_denylist() == ["preset:banking"]


def test_restart_discards_cached_crawl_progress(submission):
    from threading import enumerate as threads
    from archivebox.progressmonitor.collection import crawl_summary

    crawl, captured, _, patch = submission

    def totals():
        # Live progress serves the previous sample during a background
        # refresh. A restarted crawl must never show the deleted run.
        first = crawl_summary(crawl.pk)
        for thread in threads():
            if thread.name == "crawl-summary":
                thread.join(timeout=10)
        assert first is None
        return crawl_summary(crawl.pk)

    old = totals()
    assert old and old["snapshots"] == 1 and old["first_snapshot_at"] == captured.created_at
    patch({"status": "paused", "config": {"TIMEOUT": 75}})
    current = totals()
    assert current and current["snapshots"] == current["disk_bytes"] == 0
    assert current["first_snapshot_at"] == crawl.snapshot_set.get().created_at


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


@pytest.mark.parametrize(
    "edit,status",
    [
        ({"config": {"CRAWL_MAX_URLS": -1}}, 400),
        ({"config": {"SNAPSHOT_MAX_SIZE": "-1"}}, 400),
        ({"config": {"CRAWL_TIMEOUT": "invalid"}}, 400),
        ({"config": {"PLUGINS": "not_a_plugin"}}, 400),
        ({"label": URL * 2}, 422),
        ({"max_depth": True}, 422),
    ],
)
def test_invalid_crawl_submission_leaves_no_work(client, api_headers, edit, status):
    from archivebox.machine.models import ConfigSet

    before = Crawl.objects.count(), ConfigSet.objects.count()
    response = client.post(
        "/api/v1/crawls/crawls",
        data={"urls": [URL], "tags": ["art"], **edit},
        content_type="application/json",
        **api_headers,
    )
    assert response.status_code == status, response.content
    assert (Crawl.objects.count(), ConfigSet.objects.count()) == before


def test_crawl_edit_then_delete(client, api_headers):
    from archivebox.machine.models import ConfigSet

    response = client.post(
        "/api/v1/crawls/crawls",
        data={"urls": [URL], "config": {"CRAWL_MAX_URLS": 1}},
        content_type="application/json",
        **api_headers,
    )
    assert response.status_code == 200, response.content
    crawl = Crawl.objects.get(pk=response.json()["id"])
    path = f"/api/v1/crawls/crawl/{crawl.pk}"
    for action in ("pause", "resume", "pause", "cancel"):
        response = client.patch(path, data={"action": action, "notes": action}, content_type="application/json", **api_headers)
        assert response.status_code == 200, response.content
        crawl.refresh_from_db()
        assert crawl.notes == action
    ids = set(crawl.config_sets().values_list("pk", flat=True))
    assert ids
    deleted = client.delete(path, **api_headers)
    assert deleted.status_code == 200 and deleted.json()["deleted_snapshots"] == 0
    assert not ConfigSet.objects.filter(pk__in=ids).exists()
    assert not Crawl.objects.filter(pk=crawl.pk).exists()
    assert client.patch(path, data={"action": "resume"}, content_type="application/json", **api_headers).status_code == 404
    assert client.delete(path, **api_headers).status_code == 404
