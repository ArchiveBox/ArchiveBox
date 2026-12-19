from datetime import timedelta

import pytest
from django.utils import timezone

from archivebox.api.models import Rule
from archivebox.core.models import ArchiveResult, Snapshot, Tag
from archivebox.crawls.models import Crawl
from archivebox.personas.models import Persona
from archivebox.tests.conftest import run_archivebox_cmd


def test_initial_rules_survive_reinitialization(initialized_archive):
    def run(*args):
        return run_archivebox_cmd(list(args), cwd=initialized_archive, check=True).stdout

    check = "from archivebox.api.models import Rule; print(list(Rule.objects.filter(enabled=True).values_list('name', flat=True)))"
    initial = run("manage", "shell", "-c", check)
    assert all(name in initial for name in ("Stalled-snapshot-cleanup", "Auto-retry-failed-snapshots", "Set-depth-via-tags"))
    tags = run("manage", "shell", "-c", "from archivebox.core.models import Tag; print(list(Tag.objects.values_list('name', flat=True)))")
    assert "['depth=1']" in tags
    run(
        "manage",
        "shell",
        "-c",
        "from archivebox.api.models import Rule; from archivebox.core.models import Tag; "
        "Rule.objects.filter(signal='UPDATE').delete(); "
        "Rule.objects.filter(signal='CAPTURE_COMPLETED').update(name='Retry articles', enabled=False); "
        "Tag.objects.filter(name='depth=1').delete()",
    )
    run("init", "--quick")
    # Initialization must leave the collection exactly as the operator left it.
    state = (
        "from archivebox.api.models import Rule; from archivebox.core.models import Tag; "
        "print(list(Rule.objects.values_list('name', 'enabled')), list(Tag.objects.values_list('name', flat=True)))"
    )
    assert "[('Retry articles', False)] []" in run("manage", "shell", "-c", state)


@pytest.mark.django_db(transaction=True)
def test_snapshot_rules(admin_user):
    from importlib import import_module
    from django.apps import apps
    from django.db import connection
    from archivebox.api.snapshot_rules import tick

    # Transaction tests flush migration data between tests.
    import_module("archivebox.api.migrations.0008_default_snapshot_rules").create_rules(apps, connection.schema_editor())

    assert set(Rule.objects.values_list("signal", flat=True)) == {"UPDATE", "CAPTURE_COMPLETED", "TAGGED"}
    assert "~modified_at__past_days:2" in Rule.objects.get(signal="UPDATE").query
    assert "tags__backoff_days:retry,4,16,64,180,180,180,180,180" in Rule.objects.get(signal="CAPTURE_COMPLETED").query
    seen = set()
    now = timezone.now()
    old = now - timedelta(days=5)
    persona = Persona.objects.create(name="research", created_by=admin_user)
    crawl = Crawl.objects.create(
        urls="https://news.ycombinator.com/",
        persona=persona,
        created_by=admin_user,
        tags_str="research",
        max_depth=2,
        config={"TIMEOUT": 55, "ONLY_NEW": False},
    )

    def saved(url, status="sealed"):
        snapshot = Snapshot.objects.create(url=url, crawl=crawl, status=status, retry_at=None, config={"PERMISSIONS": "private"})
        Snapshot.objects.filter(pk=snapshot.pk).update(modified_at=old)
        snapshot.refresh_from_db()
        return snapshot

    seed = saved(crawl.urls)
    for depth in (0, 5, 1, 2, 3, 4):
        tag, _ = Tag.objects.get_or_create(name=f"depth={depth}")
        seed.tags.add(tag)
        seed.tags.add(tag)
    assert sorted(Crawl.objects.exclude(pk=crawl.pk).values_list("max_depth", flat=True)) == [1]
    for child in Crawl.objects.exclude(pk=crawl.pk):
        assert child.config["ONLY_NEW"] is True and child.persona_id == persona.pk
        assert child.snapshot_set.get().url == seed.url
    stalled = saved("https://docs.archivebox.io/", "started")
    active = saved("https://www.freebsd.org/", "started")
    ArchiveResult.objects.create(snapshot=active, plugin="screenshot", status="succeeded")
    writing = saved("https://www.python.org/", "started")
    writing.output_dir.mkdir(parents=True, exist_ok=True)
    (writing.output_dir / "index.jsonl").touch()
    failed = saved("https://www.djangoproject.com/")
    Snapshot.objects.filter(pk=failed.pk).update(notes="Save the release notes")
    partial = saved("https://github.com/ArchiveBox/ArchiveBox")
    fresh = saved("https://archivebox.io/")
    for item in (failed, partial, fresh):
        for plugin in ("screenshot", "pdf", "readability", "wget"):
            ArchiveResult.objects.create(snapshot=item, plugin=plugin, status="failed")
        ArchiveResult.objects.filter(snapshot=item).update(modified_at=old, start_ts=old, end_ts=old)
    for plugin in ("title", "singlefile", "dom", "staticfile", "hashes"):
        ArchiveResult.objects.create(snapshot=partial, plugin=plugin, status="succeeded", output_size=200)
    ArchiveResult.objects.filter(snapshot=partial).update(modified_at=old, start_ts=old, end_ts=old)
    Snapshot.objects.filter(pk=fresh.pk).update(downloaded_at=old, modified_at=now - timedelta(days=3))
    # Builder groups and text searches use the same comparisons.
    from archivebox.core.smart_folders import RuleQuery

    predicate = RuleQuery().compile(
        {
            "op": "AND",
            "rules": [
                {"field": "failed_plugins", "lookup": "gte", "value": 4},
                {"field": "saved_plugins", "lookup": "exact", "value": 0},
            ],
        },
    )
    assert set(Snapshot.objects.filter(predicate)) == {failed, fresh}
    retry_rule = Rule.objects.get(signal="CAPTURE_COMPLETED")
    Rule.objects.filter(pk=retry_rule.pk).update(enabled=False)
    tick(seen, active_ids=[str(stalled.pk), str(writing.pk), str(active.pk)])
    stalled.refresh_from_db()
    assert stalled.status == "sealed"
    tick(seen)
    assert not Crawl.objects.filter(tags_str__contains="retry").exists()
    Rule.objects.filter(pk=retry_rule.pk).update(enabled=True)
    tick(seen)
    tick(seen)
    for item in (active, writing, stalled):
        item.refresh_from_db()
    assert active.status == writing.status == "started"
    assert stalled.status == "sealed" and stalled.retry_at is None
    retry = Crawl.objects.get(tags_str__contains="retry")
    assert retry.urls == failed.url and retry.max_depth == 2
    assert retry.persona_id == persona.pk and retry.created_by_id == admin_user.pk
    assert retry.config == crawl.config
    assert retry.snapshot_set.get().config["PERMISSIONS"] == "private"
    assert retry.snapshot_set.get().notes == "Save the release notes"
    assert stalled.tags.filter(name="stalled").exists()
    assert (retry_rule.pk, failed.pk) in seen
    assert set(retry.snapshot_set.get().tags.values_list("name", flat=True)) == {"retry", "research"}
    repeated = retry.snapshot_set.get()
    ArchiveResult.objects.create(snapshot=repeated, plugin="singlefile", status="failed")
    ArchiveResult.objects.filter(snapshot=repeated).update(modified_at=old, start_ts=old, end_ts=old)
    Snapshot.objects.filter(pk=repeated.pk).update(status="sealed", retry_at=None, modified_at=old)
    Snapshot.objects.filter(pk=stalled.pk).update(modified_at=old)
    tick(seen)
    assert set(Crawl.objects.filter(tags_str__contains="retry").values_list("urls", flat=True)) == {failed.url, stalled.url}
    recovered = Snapshot.objects.get(url=stalled.url, tags__name="retry")
    assert recovered.tags.filter(name="stalled").exists()
    ArchiveResult.objects.create(snapshot=recovered, plugin="wget", status="succeeded", output_size=512)
    assert recovered.seal()
    Snapshot.objects.filter(pk=recovered.pk).update(modified_at=now - timedelta(days=365))
    Snapshot.objects.filter(pk=fresh.pk).update(downloaded_at=now, modified_at=old)
    tick(set())
    assert Crawl.objects.filter(tags_str__contains="retry").count() == 2


@pytest.mark.django_db(transaction=True)
def test_retry_backoff_stops_after_eight_attempts(admin_user):
    from importlib import import_module
    from django.apps import apps
    from django.db import connection
    from archivebox.api.snapshot_rules import tick

    import_module("archivebox.api.migrations.0008_default_snapshot_rules").create_rules(apps, connection.schema_editor())
    url = "https://qualiacomputing.com/2017/04/10/political-peacocks/"
    crawl = Crawl.objects.create(urls=url, created_by=admin_user)
    current = Snapshot.objects.create(crawl=crawl, url=url)
    for attempt, days in enumerate([4, 16, 64, 180, 180, 180, 180, 180], 1):
        ArchiveResult.objects.create(snapshot=current, plugin="wget", status="failed")
        assert current.seal()
        # Check both sides of each boundary. A new set on every pass also
        # exercises restarts while a previously queued attempt is still open.
        cutoff = timezone.now() - timedelta(days=days)
        Snapshot.objects.filter(pk=current.pk).update(modified_at=cutoff + timedelta(hours=1))
        tick(set())
        assert Crawl.objects.count() == attempt
        Snapshot.objects.filter(pk=current.pk).update(modified_at=cutoff - timedelta(hours=1))
        tick(set())
        tick(set())
        assert Crawl.objects.count() == attempt + 1
        current = Snapshot.objects.order_by("-created_at", "-pk").first()
        assert current.tags.filter(name="retry").exists()
    ArchiveResult.objects.create(snapshot=current, plugin="wget", status="failed")
    assert current.seal()
    Snapshot.objects.filter(pk=current.pk).update(modified_at=timezone.now() - timedelta(days=3650))
    tick(set())
    assert Crawl.objects.count() == 9

    # A fresh untagged capture starts its own sequence, independent of the
    # older failures. A successful retry makes the original ineligible.
    manual = Snapshot.objects.create(crawl=Crawl.objects.create(urls=url, created_by=admin_user), url=url)
    ArchiveResult.objects.create(snapshot=manual, plugin="wget", status="failed")
    assert manual.seal()
    Snapshot.objects.filter(pk=manual.pk).update(modified_at=timezone.now() - timedelta(days=5))
    tick(set())
    assert Crawl.objects.count() == 11
    saved = Snapshot.objects.order_by("-created_at", "-pk").first()
    ArchiveResult.objects.create(snapshot=saved, plugin="wget", status="succeeded", output_size=500)
    assert saved.seal()
    Snapshot.objects.filter(pk=saved.pk).update(modified_at=timezone.now() - timedelta(days=366))
    tick(set())
    assert Crawl.objects.count() == 11


@pytest.mark.django_db(transaction=True)
def test_backoff_in_editor(admin_client, admin_user, django_user_model):
    from archivebox.api.snapshot_rules import tick
    from archivebox.tests.test_webhook_views import post, webhook_input

    url = "https://www.sqlite.org/lang.html"
    other = django_user_model.objects.create_user(username="other")
    persona = Persona.objects.create(name="reading", created_by=admin_user)

    def capture(owner, profile=None):
        crawl = Crawl.objects.create(urls=url, created_by=owner, persona=profile)
        return Snapshot.objects.create(crawl=crawl, url=url)

    Tag.objects.create(name="Again")
    first = capture(admin_user)
    assert first.seal()
    Snapshot.objects.filter(pk=first.pk).update(modified_at=timezone.now() - timedelta(days=2))
    capture(other)
    capture(admin_user, persona)
    payload = webhook_input(
        name="Read again",
        signal="CAPTURE_COMPLETED",
        enabled=True,
        actions=[
            {"type": "search", "query": "tags__backoff_days:again,3,9", "periodic": True},
            {"type": "new_crawl", "tags": "again"},
        ],
    )
    assert not post(admin_client, "preview/", payload).json()["objects"]
    payload["actions"][0]["query"] = "tags__backoff_days:again,1,9"
    assert [o["id"] for o in post(admin_client, "preview/", payload).json()["objects"]] == [str(first.pk)]
    response = post(admin_client, "save/", payload)
    assert response.status_code == 200, response.content
    payload["id"] = response.json()["hook"]["id"]
    tick(set())
    next_capture = Snapshot.objects.get(tags__name="Again")
    assert next_capture.crawl.created_by_id == admin_user.pk
    assert not post(admin_client, "preview/", payload).json()["objects"]
    assert next_capture.seal()
    Snapshot.objects.filter(pk=next_capture.pk).update(modified_at=timezone.now() - timedelta(days=2))
    # The crawl reuses the existing capitalization of the tag. The search
    # must recognize it as an attempt or the schedule could loop forever.
    assert not post(admin_client, "preview/", payload).json()["objects"]
    for value in ("again", "again,0", "again,-1", "again,1,", "again,999999", ",1", "again,1.5"):
        payload["actions"][0]["query"] = f"tags__backoff_days:{value}"
        assert post(admin_client, "preview/", payload).status_code == 400


@pytest.mark.django_db(transaction=True)
def test_scheduled_search_in_editor(admin_client, admin_user):
    from archivebox.api.snapshot_rules import tick
    from archivebox.tests.test_webhook_views import post, webhook_input

    crawl = Crawl.objects.create(urls="https://www.sqlite.org/", created_by=admin_user)
    first = Snapshot.objects.create(url=crawl.urls, crawl=crawl)
    second = Snapshot.objects.create(url="https://sqlite.org/lang.html", crawl=crawl)
    other = Snapshot.objects.create(url="https://sqlite.org/forum/", crawl=crawl)
    payload = webhook_input(
        name="SQLite articles",
        signal="CAPTURE_COMPLETED",
        enabled=True,
        actions=[
            {"type": "search", "query": "domain:sqlite.org ~url:forum ~modified_at__past_days:1", "periodic": True},
            {"type": "add_tags", "add_tags": "read"},
        ],
    )
    response = post(admin_client, "save/", payload)
    assert response.status_code == 200, response.content
    hook = Rule.objects.get(pk=response.json()["hook"]["id"])
    payload["id"] = str(hook.pk)
    assert first.seal() and second.seal() and other.seal()
    assert not first.tags.filter(name="read").exists()
    assert not post(admin_client, "preview/", payload).json()["objects"]
    Snapshot.objects.filter(crawl=crawl).update(modified_at=timezone.now() - timedelta(days=2))
    preview = post(admin_client, "preview/", payload)
    assert {row["id"] for row in preview.json()["objects"]} == {str(first.pk), str(second.pk)}
    assert not first.tags.filter(name="read").exists()
    seen = set()
    tick(seen)
    assert first.tags.filter(name="read").exists() and not other.tags.filter(name="read").exists()
    assert second.tags.filter(name="read").exists()
    assert seen == {(hook.pk, first.pk), (hook.pk, second.pk)}
    tick(seen)
    hook.refresh_from_db()
    assert hook.num_uses_succeeded == 2
    # With a fresh runner a still-matching snapshot can be delivered again.
    tick(set())
    hook.refresh_from_db()
    assert hook.num_uses_succeeded == 4
    for invalid in (
        {"actions": [{"type": "search", "query": "status:sealed", "periodic": 1}, payload["actions"][1]]},
        {"signal": "TAGGED"},
        {"signal": "FOLDER_LEFT", "folder_id": "*"},
        {"actions": [{"type": "search", "query": "unknown:1"}, payload["actions"][1]]},
        {"actions": [{"type": "new_crawl", "max_depth": 5}]},
    ):
        assert post(admin_client, "save/", {**payload, "id": str(hook.pk), **invalid}).status_code == 400


@pytest.mark.django_db(transaction=True)
def test_immediate_snapshot_search(admin_client, admin_user):
    from archivebox.tests.test_webhook_views import post, webhook_input

    payload = webhook_input(
        name="SQLite forum",
        signal="CAPTURE_COMPLETED",
        enabled=True,
        actions=[
            {"type": "search", "query": "url:forum", "periodic": False},
            {"type": "add_tags", "add_tags": "discussion"},
        ],
    )
    assert post(admin_client, "save/", payload).status_code == 200
    crawl = Crawl.objects.create(urls="https://sqlite.org/", created_by=admin_user)
    site = Snapshot.objects.create(url=crawl.urls, crawl=crawl)
    forum = Snapshot.objects.create(url="https://sqlite.org/forum/", crawl=crawl)
    # A simple event search should not materialize the folder tree.
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from archivebox.core.models import Folder

    with CaptureQueriesContext(connection) as queries:
        assert site.seal() and forum.seal()
    assert not any(f'FROM "{Folder._meta.db_table}"' in entry["sql"] for entry in queries)
    assert not site.tags.filter(name="discussion").exists()
    assert forum.tags.filter(name="discussion").exists()


@pytest.mark.parametrize(
    "edit",
    [{"enabled": False}, {"auth_token": "Bearer webhook-editor-regression"}, {"headers": {"Accept": "application/json"}}],
    ids=["disabled", "token", "headers"],
)
def test_rollback_preserves_edited_rules(initialized_archive, edit):
    import sqlite3
    from contextlib import closing

    def schema(db):
        return db.execute("SELECT type, name, sql FROM sqlite_master ORDER BY type, name").fetchall()

    with closing(sqlite3.connect(initialized_archive / "index.sqlite3")) as db:
        before = schema(db)
        # Save with the real token field so rollback sees the encrypted value.
        run_archivebox_cmd(
            ["manage", "shell", "-c", f"from archivebox.api.models import Rule; Rule.objects.filter(signal='UPDATE').update(**{edit!r})"],
            cwd=initialized_archive,
            check=True,
        )
        fields = "SELECT actions, enabled, auth_token, headers FROM api_outboundwebhook"
        edited = db.execute(fields + " WHERE signal='UPDATE'").fetchone()
        assert edited and "status:started" in edited[0]
        if "auth_token" in edit:
            assert edited[2] and "webhook-editor-regression" not in edited[2]
        run_archivebox_cmd(["manage", "migrate", "api", "0007", "--noinput"], cwd=initialized_archive, check=True)
        assert schema(db) == before
        assert db.execute(fields).fetchall() == [edited]
        run_archivebox_cmd(["manage", "migrate", "api", "--noinput"], cwd=initialized_archive, check=True)
        assert schema(db) == before
        assert db.execute(fields + " WHERE signal='UPDATE'").fetchall() == [edited]
        assert db.execute("SELECT count(*) FROM api_outboundwebhook").fetchone() == (3,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
