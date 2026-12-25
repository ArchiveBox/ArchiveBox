from archivebox.tests import require
import json

import pytest
from django.db import transaction

from archivebox.api.models import Rule
from archivebox.api.webhook_events import emit_event, event_catalog
from archivebox.core.models import Snapshot, Tag
from archivebox.crawls.models import Crawl
from archivebox.machine.models import Process

pytestmark = pytest.mark.django_db(transaction=True)


def subscription(name, signal, actions, **kwargs):
    hook = Rule(name=name, ref="archivebox.core.models.Snapshot", signal=signal, actions=actions, **kwargs)
    hook.full_clean()
    hook.save()
    return hook


def records(hook):
    return Process.objects.filter(worker_type="rule", env__ARCHIVEBOX_RULE_ID=str(hook.pk)).order_by("created_at", "pk")


def test_create_delete_payload_and_transaction_commit():
    actions = [{"type": "python", "code": "import sys; print(sys.stdin.read())"}]
    created = subscription("creation", "CREATE", actions)
    deleted = subscription("deletion", "DELETE", actions)
    crawl = Crawl.objects.create(urls="https://news.ycombinator.com/")
    with transaction.atomic():
        snapshot = Snapshot.objects.create(crawl=crawl, url="https://news.ycombinator.com/")
        assert not records(created).exists()
    output = json.loads(records(created).get().stdout)
    assert output["id"] == str(snapshot.pk)
    assert output["url"] == snapshot.url
    assert output["object_type"] == "core.Snapshot"
    assert output["event"] == "CREATE"

    pk = str(snapshot.pk)
    # The real deletion path removes files outside the collector's DB transaction;
    # its post_delete callback must preserve identity after that collector commits.
    Snapshot.objects.only("id").get(pk=pk).delete()
    output = json.loads(records(deleted).get().stdout)
    assert output["id"] == pk
    assert output["url"] == "https://news.ycombinator.com/"
    assert output["event"] == "DELETE"


def test_snapshot_create_payload_includes_initial_crawl_tags():
    hook = subscription("creation with tags", "CREATE", [{"type": "python", "code": "import sys; print(sys.stdin.read())"}])
    crawl = Crawl.objects.create(urls="https://news.ycombinator.com/", tags_str="News, Research")
    snapshot = Snapshot.objects.create(crawl=crawl, url="https://news.ycombinator.com/")
    payload = json.loads(records(hook).get().stdout)
    assert payload["tags"] == sorted(snapshot.tags.values_list("name", flat=True)) == ["News", "Research"]


def test_snapshot_update_input_freezes_tags_before_commit():
    crawl = Crawl.objects.create(urls="https://news.ycombinator.com/", tags_str="News")
    snapshot = Snapshot.objects.create(crawl=crawl, url="https://news.ycombinator.com/")
    hook = subscription("updated tags", "UPDATE", [{"type": "python", "code": "import sys; print(sys.stdin.read())"}])
    with transaction.atomic():
        snapshot.title = "Changed title"
        snapshot.save(update_fields=["title"])
        snapshot.save_tags(["Later"])
    payload = json.loads(records(hook).get().stdout)
    assert payload["tags"] == ["News"]
    assert list(snapshot.tags.values_list("name", flat=True)) == ["Later"]


def test_result_failure_projection_emits_completion_once():
    from archivebox.core.models import ArchiveResult
    from archivebox.services.snapshot_service import finalize_completed_snapshot

    crawl = Crawl.objects.create(urls="https://news.ycombinator.com/")
    snapshot = Snapshot.objects.create(crawl=crawl, url="https://news.ycombinator.com/", status="started")
    result = ArchiveResult.objects.create(snapshot=snapshot, plugin="wget", hook_name="on_Snapshot__wget", status="started")
    hook = Rule(
        name="result completion",
        ref="archivebox.core.models.ArchiveResult",
        signal="CAPTURE_COMPLETED",
        actions=[{"type": "python", "code": "import sys; print(sys.stdin.read())"}],
    )
    hook.full_clean()
    hook.save()
    finalize_completed_snapshot(str(snapshot.pk), owned_retry_at=snapshot.retry_at, error="Capture worker exited")
    result.refresh_from_db()
    assert result.status == "failed" and result.end_ts
    payload = json.loads(records(hook).get().stdout)
    assert payload["id"] == str(result.pk) and payload["status"] == "failed"
    assert payload["notes"] == "Capture worker exited"
    ArchiveResult.objects.filter(pk=result.pk).update(status="failed")
    assert records(hook).count() == 1


def test_rollback_and_action_writes_do_not_dispatch_more_sequences():
    hook = subscription("tag created", "CREATE", [{"type": "add_tags", "add_tags": "news"}])
    updated = subscription("observe updates", "UPDATE", [{"type": "python", "code": "print('updated')"}])
    crawl = Crawl.objects.create(urls="https://news.ycombinator.com/")
    with pytest.raises(ValueError), transaction.atomic():
        Snapshot.objects.create(crawl=crawl, url="https://news.ycombinator.com/rollback")
        raise ValueError("rollback")
    assert not records(hook).exists()
    snapshot = Snapshot.objects.create(crawl=crawl, url="https://news.ycombinator.com/")
    assert list(snapshot.tags.values_list("name", flat=True)) == ["news"]
    assert records(hook).count() == 1
    assert not records(updated).exists()


def test_explicit_m2m_signal_and_stop_processing():
    crawl = Crawl.objects.create(urls="https://news.ycombinator.com/")
    snapshot = Snapshot.objects.create(crawl=crawl, url="https://news.ycombinator.com/")
    hook = subscription("first", "M2M_ADD", [{"type": "python", "code": "print('first')"}], stop_processing=True)
    later = subscription("later", "M2M_ADD", [{"type": "python", "code": "print('later')"}])
    tag = Tag.objects.create(name="top stories")
    snapshot.tags.add(tag)
    assert records(hook).get().stdout.strip() == "first"
    assert records(later).get().stdout.strip() == "later"

    # A failed step can stop this sequence, later rules, or both. Each
    # membership change starts fresh, even if the previous delivery failed.
    hook.actions = [{"type": "shell", "command": "exit 4"}, {"type": "add_tags", "add_tags": "review"}]
    hook.save()
    snapshot.tags.add(Tag.objects.create(name="front page"))
    assert require(records(hook).last()).exit_code == 4
    assert not snapshot.tags.filter(name="review").exists()
    assert records(later).count() == 1

    hook.stop_on_failure = False
    hook.save()
    snapshot.tags.add(Tag.objects.create(name="engineering"))
    assert snapshot.tags.filter(name="review").exists()
    assert records(later).count() == 1

    hook.stop_processing = False
    hook.stop_on_failure = True
    hook.save()
    snapshot.tags.add(Tag.objects.create(name="articles"))
    assert require(records(hook).last()).exit_code == 4
    assert records(later).count() == 2


def test_blocking_preparation_changes_native_config_and_failure_stops_capture():
    from abx_plugins.plugins.base.django import webhook_event

    crawl = Crawl.objects.create(urls="https://news.ycombinator.com/")
    snapshot = Snapshot.objects.create(crawl=crawl, url="https://news.ycombinator.com/")
    hook = subscription("prepare", "BEFORE_CAPTURE", [{"type": "config_overrides", "config_overrides": {"YTDLP_MAX_SIZE": "1256m"}}])
    emit_event(snapshot, "BEFORE_CAPTURE")
    snapshot.refresh_from_db()
    assert snapshot.config["YTDLP_MAX_SIZE"] == "1256m"
    assert records(hook).get().exit_code == 0
    hook.actions = [{"type": "shell", "command": "printf 'preparation failed' >&2; exit 4"}]
    hook.save()
    with pytest.raises(RuntimeError, match="BEFORE_CAPTURE rule failed"):
        webhook_event.send(sender=Snapshot, instance=snapshot, event="BEFORE_CAPTURE")
    assert require(records(hook).last()).exit_code == 4
    assert not snapshot.archiveresult_set.exists()


def test_event_catalog_uses_model_icons_and_only_valid_membership_arguments():
    from signal_webhooks.utils import model_from_reference

    for item in event_catalog():
        assert item["emoji"] == getattr(model_from_reference(item["ref"]), "emoji")
        membership = any(event.get("membership") for event in item["events"])
        assert membership == (item["ref"] == "archivebox.core.models.Snapshot")


def test_late_native_model_registration_exposes_and_delivers_events(admin_client):
    from django.contrib.auth.models import Group
    from django.core.exceptions import ValidationError
    from signal_webhooks.settings import webhook_settings
    from signal_webhooks.utils import reference_for_model
    from abx_plugins.plugins.base.django import register_webhooks, webhook_event
    from archivebox.tests.test_webhook_views import BASE, HOST, post, webhook_input

    ref = reference_for_model(Group)
    assert ref not in webhook_settings.HOOKS
    register_webhooks(Group, events={"CREATE": {"label": "Group created"}, "REVIEWED": {}})
    try:
        register_webhooks(Group)
        assert getattr(Group, "webhook_events") == {"CREATE": {"label": "Group created"}, "REVIEWED": {}}
        response = admin_client.get(BASE + "data/", HTTP_HOST=HOST)
        assert response.status_code == 200
        data = response.json()
        entry = next(item for item in data["models"] if item["ref"] == ref)
        assert entry["emoji"]
        assert [event["label"] for event in entry["events"] if event["key"] == "CREATE"] == ["Group created"]
        assert next(event for event in entry["events"] if event["key"] == "REVIEWED")["label"] == "Reviewed"
        assert data["signal_labels"]["REVIEWED"] == "Reviewed"

        hooks = {}
        for event in ("CREATE", "REVIEWED"):
            response = post(
                admin_client,
                "save/",
                webhook_input(
                    name=f"Group {event}",
                    ref=ref,
                    signal=event,
                    enabled=True,
                    actions=[{"type": "python", "code": "import sys; print(sys.stdin.read())"}],
                ),
            )
            assert response.status_code == 200, response.content
            hooks[event] = Rule.objects.get(name=f"Group {event}")
            hooks[event].full_clean()

        # Only the live sender knows why this group was reviewed.
        reviewed_rule = {"id": str(hooks["REVIEWED"].pk)}
        assert post(admin_client, "preview/", reviewed_rule).json() == {"available": False, "objects": []}
        assert post(admin_client, "run/", reviewed_rule).status_code == 400
        group = Group.objects.create(name="Reviewed captures")
        process = records(hooks["CREATE"]).get()
        assert process.exit_code == 0
        created = json.loads(process.stdout)
        assert created["id"] == str(group.pk) and created["name"] == group.name
        assert created["object_type"] == "auth.Group" and created["event"] == "CREATE"
        with transaction.atomic():
            webhook_event.send(sender=Group, instance=group, event="REVIEWED", reason="manual")
            assert not records(hooks["REVIEWED"]).exists()
        process = records(hooks["REVIEWED"]).get()
        assert process.exit_code == 0
        reviewed = json.loads(process.stdout)
        assert reviewed["id"] == str(group.pk) and reviewed["name"] == group.name
        assert reviewed["object_type"] == "auth.Group" and reviewed["event"] == "REVIEWED"
        assert reviewed["reason"] == "manual"

        invalid = Rule(
            name="Unsupported review",
            ref=reference_for_model(Tag),
            signal="REVIEWED",
            endpoint="https://example.com/",
        )
        with pytest.raises(ValidationError, match="Choose an event for this object type"):
            invalid.full_clean()

        webhook_settings.HOOKS[ref] = None
        register_webhooks(Group)
        assert webhook_settings.HOOKS[ref] is None
        assert all(item["ref"] != ref for item in event_catalog())
        Group.objects.create(name="Unsubscribed captures")
        assert records(hooks["CREATE"]).count() == 1
        webhook_event.send(sender=Group, instance=group, event="REVIEWED")
        assert records(hooks["REVIEWED"]).count() == 1
    finally:
        Rule.objects.filter(ref=ref).delete()
        webhook_settings.HOOKS.pop(ref)
        delattr(Group, "webhook_events")


def test_registered_process_status_events_follow_real_subprocess(tmp_path):
    import sys
    from abx_plugins.plugins.base.django import register_webhooks
    from archivebox.machine.models import Machine, NetworkInterface

    # Initialize the runner before subscribing so its own startup is not an event
    # belonging to the child process under test.
    Process.current()
    declarations = getattr(Process, "webhook_events")
    transitions = getattr(Process, "webhook_status_events")
    register_webhooks(Process)
    assert getattr(Process, "webhook_events") is declarations
    assert getattr(Process, "webhook_status_events") is transitions
    hooks = {}
    for event in ("STARTED", "EXITED"):
        hook = Rule(
            name=f"Process {event}",
            ref="archivebox.machine.models.Process",
            signal=event,
            actions=[{"type": "python", "code": "import sys; print(sys.stdin.read())"}],
        )
        hook.full_clean()
        hook.save()
        hooks[event] = hook
    process = Process.objects.create(
        machine=Machine.current(),
        iface=NetworkInterface.current(),
        cmd=[sys.executable, "-c", "print('child completed')"],
        pwd=str(tmp_path),
    )
    process.launch()
    assert process.status == "exited" and process.exit_code == 0
    assert process.stdout.strip() == "child completed"
    for event, status in (("STARTED", "running"), ("EXITED", "exited")):
        action = records(hooks[event]).get()
        assert action.exit_code == 0
        payload = json.loads(action.stdout)
        assert payload["id"] == str(process.pk)
        assert payload["event"] == event and payload["status"] == status


def test_hook_writes_check_unrelated_rules_once_and_see_new_subscriptions(tmp_path):
    import sys
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from archivebox.core.models import ArchiveResult
    from archivebox.machine.models import Machine, NetworkInterface

    actions = [{"type": "python", "code": "import sys; print(sys.stdin.read())"}]
    subscription("snapshot only", "CAPTURE_COMPLETED", actions)
    crawl = Crawl.objects.create(urls="https://news.ycombinator.com/")
    snapshot = Snapshot.objects.create(crawl=crawl, url="https://news.ycombinator.com/")
    result = ArchiveResult(snapshot=snapshot, plugin="wget", hook_name="on_Snapshot__wget", status="started")
    Process.current()
    process = Process(
        machine=Machine.current(),
        iface=NetworkInterface.current(),
        cmd=[sys.executable, "-c", "print('child completed')"],
        pwd=str(tmp_path),
        status=Process.StatusChoices.RUNNING,
    )
    for row in (result, process):
        with CaptureQueriesContext(connection) as queries:
            row.save()
        lookups = [q for q in queries if Rule._meta.db_table in q["sql"]]
        assert len(lookups) == 1

    result.status = "succeeded"
    with CaptureQueriesContext(connection) as queries:
        result.save(update_fields=["status"])
    assert len([q for q in queries if Rule._meta.db_table in q["sql"]]) == 1

    # Another node can register a rule between writes to the same instance.
    hook = Rule(name="result completion", ref="archivebox.core.models.ArchiveResult", signal="CAPTURE_COMPLETED", actions=actions)
    hook.full_clean()
    hook.save()
    result.status = "failed"
    result.save(update_fields=["status"])
    payload = json.loads(records(hook).get().stdout)
    assert payload["id"] == str(result.pk) and payload["status"] == "failed"


def test_result_update_can_subscribe_before_commit():
    from archivebox.core.models import ArchiveResult

    crawl = Crawl.objects.create(urls="https://news.ycombinator.com/")
    snapshot = Snapshot.objects.create(crawl=crawl, url="https://news.ycombinator.com/")
    result = ArchiveResult.objects.create(snapshot=snapshot, plugin="wget", hook_name="on_Snapshot__wget", status="started")
    with transaction.atomic():
        result.status = "succeeded"
        result.save(update_fields=["status"])
        hook = Rule(
            name="result update",
            ref="archivebox.core.models.ArchiveResult",
            signal="UPDATE",
            actions=[{"type": "python", "code": "import sys; print(sys.stdin.read())"}],
        )
        hook.full_clean()
        hook.save()
        assert not records(hook).exists()
    payload = json.loads(records(hook).get().stdout)
    assert payload["id"] == str(result.pk) and payload["status"] == "succeeded"


def test_process_heartbeat_does_not_read_or_emit_unsaved_status(tmp_path):
    import sys
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from archivebox.machine.models import Machine, NetworkInterface

    Process.current()
    hook = Rule(
        name="Process actually started",
        ref="archivebox.machine.models.Process",
        signal="STARTED",
        actions=[{"type": "python", "code": "import sys; print(sys.stdin.read())"}],
    )
    hook.full_clean()
    hook.save()
    process = Process.objects.create(
        machine=Machine.current(),
        iface=NetworkInterface.current(),
        cmd=[sys.executable, "-c", "print('child completed')"],
        pwd=str(tmp_path),
    )
    stored_status = process.status
    previous_heartbeat = process.modified_at
    process.status = Process.StatusChoices.RUNNING
    with CaptureQueriesContext(connection) as queries:
        process.heartbeat()
    process.refresh_from_db()
    assert process.modified_at > previous_heartbeat
    assert process.status == stored_status
    assert not records(hook).exists()
    assert not any(query["sql"].startswith('SELECT "machine_process"."status"') for query in queries)

    process.launch()
    assert process.status == "exited" and process.exit_code == 0
    payload = json.loads(records(hook).get().stdout)
    assert payload["id"] == str(process.pk)
    assert payload["status"] == "running" and payload["event"] == "STARTED"


def test_concurrent_webhooks_keep_each_groups_permissions():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.contrib.auth.models import Group, Permission
    from django.db import connections
    from signal_webhooks.settings import webhook_settings

    # Reading a many-to-many field can yield to a second webhook before
    # Django has finished building the first object's fields.
    groups = [Group.objects.create(name=name) for name in ("Readers", "Editors")]
    permissions = list(Permission.objects.order_by("pk")[:2])
    for group, permission in zip(groups, permissions, strict=True):
        group.permissions.add(permission)
    start = Barrier(len(groups))

    def serialize(group):
        try:
            start.wait(timeout=10)
            return webhook_settings.SERIALIZER(group)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=len(groups)) as workers:
        for group, permission, payload in zip(groups, permissions, workers.map(serialize, groups), strict=True):
            assert payload["pk"] == group.pk
            assert payload["fields"]["name"] == group.name
            assert payload["fields"]["permissions"] == [permission.pk]


@pytest.mark.parametrize("stop_processing", [False, True])
def test_independent_completion_rule_runs_before_crawl_release(stop_processing):
    from archivebox.core.models import ArchiveResult
    from archivebox.crawls.locks import crawl_lifecycle_lock

    crawl = Crawl.objects.create(urls="https://www.wsj.com/")
    snapshot = Snapshot.objects.create(crawl=crawl, url=crawl.urls)
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="chrome",
        hook_name="on_Snapshot__30_chrome_navigate",
        status="failed",
        output_str="HTTP 401: document request failed",
    )
    script = subscription("external", "CAPTURE_COMPLETED", [{"type": "shell", "command": "exit 4"}], stop_processing=stop_processing)
    tag = subscription(
        "tag 401",
        "CAPTURE_COMPLETED",
        [
            {"type": "search", "query": 'archiveresult__chrome__on_snapshot__30_chrome_navigate__failed__output_str__iregex:"^HTTP 401"'},
            {"type": "add_tags", "add_tags": "restricted"},
        ],
    )
    with crawl_lifecycle_lock(str(crawl.pk)) as claimed:
        assert claimed and snapshot.seal()
        assert not records(script).exists()
        assert snapshot.tags.filter(name="restricted").exists() == (not stop_processing)
    assert records(script).get().exit_code == 4
    assert records(tag).count() == int(not stop_processing)
