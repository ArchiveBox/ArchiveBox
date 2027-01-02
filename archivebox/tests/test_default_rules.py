from datetime import timedelta

import pytest
from django.utils import timezone

from archivebox.api.models import Rule
from archivebox.core.models import Snapshot
from archivebox.crawls.models import Crawl
from archivebox.tests.conftest import run_archivebox_cmd


@pytest.mark.django_db
def test_periodic_retry_respects_remaining_depth_and_only_new(admin_user):
    from archivebox.api.snapshot_rules import new_crawl

    root = "https://github.com/ArchiveBox/ArchiveBox/wiki/Web-Archiving-Community"
    linked = "https://news.ycombinator.com/item?id=18728546"
    crawl = Crawl.objects.create(urls=root, created_by=admin_user, max_depth=1, config={"ONLY_NEW": True, "PERMISSIONS": "private"})
    parent = crawl.create_snapshots_from_urls()[0]
    child = crawl.create_discovered_snapshots(parent, [{"url": linked}], depth=1)[0]

    for source, remaining in ((child, 0), (parent, 1)):
        job = new_crawl(source, {"tags": "retry"}, {"event": "PERIODIC"})
        seed = Snapshot.objects.get(pk=job["snapshot_id"])
        assert seed.url == source.url
        assert seed.crawl.max_depth == remaining
        assert seed.crawl.config["ONLY_NEW"] is True
        assert seed.crawl.create_discovered_snapshots(seed, [{"url": linked}], depth=1) == []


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
        "Rule.objects.filter(name='🛑 Stalled-snapshot-cleanup').delete(); Rule.objects.filter(signal='BEFORE_QUEUE').delete(); "
        "from archivebox.plugins.discovery import get_rule_plugins; "
        "defaults = Rule.objects.filter(pk__in=get_rule_plugins()); "
        "name, ref = defaults.values_list('name', 'ref').first(); "
        "defaults.delete(); "
        "Rule.objects.filter(signal='PERIODIC', name='↻ Auto-retry-failed-snapshots').update(name='Retry articles', enabled=False); "
        "Rule.objects.create(name=name, enabled=False, signal='UPDATE', ref=ref, "
        "actions=[dict(type='add_tags', add_tags='custom')]); "
        "Tag.objects.filter(name='depth=1').delete()",
    )
    run("manage", "migrate", "api", "0009", "--noinput")
    run("init", "--quick")
    # Initialization must leave the collection exactly as the operator left it.
    state = (
        "from archivebox.api.models import Rule; from archivebox.core.models import Tag; "
        "custom = Rule.objects.get(signal='UPDATE'); "
        "assert custom.actions == [dict(type='add_tags', add_tags='custom')] and not custom.enabled; "
        "print(list(Rule.objects.exclude(pk=custom.pk).values_list('name', 'enabled')), list(Tag.objects.values_list('name', flat=True)))"
    )
    assert "[('Retry articles', False)] []" in run("manage", "shell", "-c", state)


def test_snapshot_rules(initialized_archive):
    # Run against the initialized collection so the rule's Python subprocess
    # and the scheduler both see the same database and archive directory.
    from textwrap import dedent

    script = dedent("""
    from datetime import timedelta
    from django.contrib.auth import get_user_model
    from django.utils import timezone
    from archivebox.api.models import Rule
    from signal_webhooks.settings import webhook_settings
    from archivebox.api.snapshot_rules import matching_snapshots, tick
    from archivebox.api.webhooks import deliver_webhooks
    from archivebox.crawls.base_algorithm import queue_policy
    from archivebox.core.models import ArchiveResult, Snapshot, Tag
    from archivebox.crawls.models import Crawl
    from archivebox.machine.models import Process
    from archivebox.personas.models import Persona

    admin_user = get_user_model().objects.create_superuser(username="collector", password="testpassword")
    from archivebox.plugins.discovery import get_plugin_apps, get_plugin_catalog
    outcomes = {tag for app in get_plugin_apps().values() for tag in getattr(app, "RETRY_TAGS", ())}
    plugins = sorted(get_plugin_catalog().keys())
    # Each installed plugin can contribute subscriptions independently.
    # Validate their actual actions as well as the original default events.
    expected = {"PERIODIC", "CAPTURE_COMPLETED", "TAGGED", "BEFORE_QUEUE"}
    for rule in Rule.objects.all():
        rule.full_clean()
        if rule.plugin and rule.signal == "BEFORE_CAPTURE":
            expected.add("BEFORE_CAPTURE")
    assert set(Rule.objects.values_list("signal", flat=True)) == expected
    assert "~modified_at__past_days:2" in Rule.objects.get(name="🛑 Stalled-snapshot-cleanup", signal="PERIODIC").query
    assert "~modified_at__past_days:4" in Rule.objects.get(name="↻ Auto-retry-failed-snapshots", signal="PERIODIC").query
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
    ArchiveResult.objects.create(snapshot=active, plugin=plugins[0], status="succeeded")
    writing = saved("https://www.python.org/", "started")
    writing.output_dir.mkdir(parents=True, exist_ok=True)
    (writing.output_dir / "index.jsonl").touch()
    failed = saved("https://www.djangoproject.com/")
    failed.add_tag_ids([Tag.get_or_create_by_name(tag)[0].pk for tag in outcomes])
    Snapshot.objects.filter(pk=failed.pk).update(notes="Save the release notes", modified_at=old)
    partial = saved("https://github.com/ArchiveBox/ArchiveBox")
    fresh = saved("https://archivebox.io/")
    for item in (failed, partial, fresh):
        for plugin in plugins[:4]:
            ArchiveResult.objects.create(snapshot=item, plugin=plugin, status="failed")
        ArchiveResult.objects.filter(snapshot=item).update(modified_at=old, start_ts=old, end_ts=old)
    for plugin in plugins[4:9]:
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
    # Open captures outside this owner and persona must not block the retry.
    other = get_user_model().objects.create_user(username="other")
    for owner, profile in ((other, persona), (admin_user, None)):
        separate = Crawl.objects.create(urls=failed.url, created_by=owner, persona=profile)
        Snapshot.objects.create(crawl=separate, url=failed.url)
    attempts = Snapshot.objects.filter(url=failed.url, crawl__persona=persona, crawl__created_by=admin_user)
    retry_rule = Rule.objects.get(name="↻ Auto-retry-failed-snapshots", signal="PERIODIC")
    # Preview the installed rule through the same editor that saves Python actions.
    from django.test import Client
    client = Client(HTTP_HOST="admin.archivebox.localhost:5797")
    assert client.login(username="collector", password="testpassword")
    payload = {"id": str(retry_rule.pk), "actions": retry_rule.actions}
    preview = client.post("/admin/rules/preview/", payload, content_type="application/json")
    assert preview.status_code == 200, preview.content
    assert [row["id"] for row in preview.json()["objects"]] == [str(failed.pk)]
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
    assert retry.retry_at == retry.snapshot_set.get().retry_at == old + timedelta(days=4)
    assert queue_policy().select(Crawl.objects.filter(pk=retry.pk)) == retry.pk
    assert queue_policy().select(retry.snapshot_set.all()) == retry.snapshot_set.get().pk
    assert retry.persona_id == persona.pk and retry.created_by_id == admin_user.pk
    assert retry.config == crawl.config
    assert retry.snapshot_set.get().config["PERMISSIONS"] == "private"
    assert retry.snapshot_set.get().notes == "Save the release notes"
    assert stalled.tags.filter(name="stalled").exists()
    assert (retry_rule.pk, failed.pk) in seen
    assert set(retry.snapshot_set.get().tags.values_list("name", flat=True)) == {"retry", "retries=1", "research"}
    repeated = retry.snapshot_set.get()
    assert set(failed.tags.values_list("name", flat=True)) == {*outcomes, "research", f"retried={timezone.localdate(repeated.created_at)}"}
    # A fresh runner has no in-memory delivery history. The search must
    # exclude the marked source before a second Python action is launched.
    actions = Process.objects.filter(worker_type="rule", env__ARCHIVEBOX_RULE_ID=str(retry_rule.pk))
    assert actions.count() == 1
    assert actions.get().env["ARCHIVEBOX_EVENT"] == "PERIODIC"
    tick(set())
    assert actions.count() == 1, actions.count()
    ArchiveResult.objects.create(snapshot=repeated, plugin=plugins[4], status="failed")
    ArchiveResult.objects.filter(snapshot=repeated).update(modified_at=old, start_ts=old, end_ts=old)
    Snapshot.objects.filter(pk=repeated.pk).update(status="sealed", retry_at=None, modified_at=old)
    Snapshot.objects.filter(pk=stalled.pk).update(modified_at=old)
    tick(seen)
    assert set(Crawl.objects.filter(tags_str__contains="retry").values_list("urls", flat=True)) == {failed.url, stalled.url}
    assert retry_rule.actions[1]["type"] == "python"
    # The queue checks both dates independently. Neither may admit a job early.
    previous = repeated
    for attempt, days in enumerate((16, 64, 180, 180, 180, 180, 180), 2):
        current = attempts.get(status="queued")
        assert current.retry_at == current.crawl.retry_at == old + timedelta(days=days)
        assert queue_policy().select(Crawl.objects.filter(pk=current.crawl_id)) is None
        assert queue_policy().select(attempts.filter(pk=current.pk)) is None
        assert current.crawl.persona_id == persona.pk
        assert current.crawl.created_by_id == admin_user.pk
        assert current.tags.filter(name="retry").exists()
        assert current.tags.get(name__startswith="retries=").name == f"retries={attempt}"
        assert previous.tags.get(name__startswith="retries=").name == f"retries={attempt - 1}"
        assert "retries=" not in current.crawl.tags_str
        assert not current.tags.filter(name__startswith="retried=").exists()
        assert previous.tags.get(name__startswith="retried=").name == f"retried={timezone.localdate(current.created_at)}"
        if attempt == 2:
            query = {"crawl_id": str(current.crawl_id), "expanded_crawl": str(current.crawl_id)}
            card = client.get("/progress.json", query).json()["active_crawls"][0]
            assert card["retry_at"] == int(current.retry_at.timestamp() * 1000)
            assert "retry_history" not in card
            history = card["active_snapshots"][0]["retry_history"]
            assert [row["id"] for row in history] == [str(previous.pk), str(failed.pk)], history
            assert plugins[4] in history[0]["reason"] and plugins[3] in history[1]["reason"], history
            scoped = client.get("/progress.json", {"snapshot_id": str(current.pk)}).json()["active_crawls"][0]
            assert "retry_history" not in scoped and "retry_history" not in scoped["active_snapshots"][0]
        previous = current
        assert attempts.count() == attempt + 1
        ArchiveResult.objects.create(snapshot=current, plugin=plugins[3], status="failed")
        assert current.seal()
        Snapshot.objects.filter(pk=current.pk).update(modified_at=old)
        tick(seen)

    # Eight attempts plus one stalled capture. Exhaustion must prevent
    # launching Python, even when the next runner has no delivery history.
    assert actions.count() == 9, actions.count()
    Snapshot.objects.filter(pk=current.pk).update(modified_at=now - timedelta(days=3650))
    recovered = Snapshot.objects.get(url=stalled.url, tags__name="retry")
    assert recovered.tags.filter(name="stalled").exists()
    stalled_card = client.get("/progress.json", {"crawl_id": str(recovered.crawl_id)}).json()["active_crawls"][0]
    assert stalled_card["active_snapshots"][0]["retry_history"] == [{"id": str(stalled.pk), "reason": "Capture stalled"}]
    ArchiveResult.objects.create(snapshot=recovered, plugin=plugins[3], status="succeeded", output_size=512)
    assert recovered.seal()
    Snapshot.objects.filter(pk=recovered.pk).update(modified_at=now - timedelta(days=365))
    Snapshot.objects.filter(pk=fresh.pk).update(downloaded_at=now, modified_at=old)
    tick(set())
    assert actions.count() == 9, actions.count()
    assert attempts.count() == 9
    # Every retry keeps its own number even after subsequent attempts and a restart.
    for number, snapshot in enumerate(attempts.exclude(pk=failed.pk).order_by("created_at", "pk"), 1):
        assert snapshot.tags.get(name__startswith="retries=").name == f"retries={number}"
    assert attempts.filter(tags__name__startswith="retried=").count() == 8
    assert not current.tags.filter(name__startswith="retried=").exists()
    assert stalled.tags.get(name__startswith="retried=").name == f"retried={timezone.localdate(recovered.created_at)}"
    assert not recovered.tags.filter(name__startswith="retried=").exists()
    assert Snapshot.objects.filter(url=stalled.url).count() == 2
    assert Snapshot.objects.filter(url=fresh.url).count() == 1
    # A manual capture starts a new sequence, even for an exhausted URL.
    manual_crawl = Crawl.objects.create(urls=failed.url, persona=persona, created_by=admin_user)
    manual = Snapshot.objects.create(crawl=manual_crawl, url=failed.url)
    ArchiveResult.objects.create(snapshot=manual, plugin=plugins[3], status="failed")
    assert manual.seal()
    attempts.filter(pk=manual.pk).update(modified_at=old)
    selected = matching_snapshots(retry_rule, attempts).get()
    assert selected.pk == manual.pk
    # New activity between selection and Python startup invalidates the match.
    attempts.filter(pk=manual.pk).update(modified_at=now)
    deliver_webhooks(selected, webhook_settings.SERIALIZER(selected), retry_rule.signal, subscriptions=[retry_rule])
    assert actions.count() == 10
    assert not attempts.filter(status="queued").exists()
    attempts.filter(pk=manual.pk).update(modified_at=old)
    tick(set())
    restarted = attempts.get(status="queued")
    assert restarted.tags.get(name__startswith="retries=").name == "retries=1"
    assert restarted.retry_at == restarted.crawl.retry_at == old + timedelta(days=4)
    # A saved result can request a retry even when most outputs succeeded.
    # Use the same partial capture and backoff as the ordinary failure cases.
    assert not Snapshot.objects.filter(url=partial.url, status="queued").exists()
    partial.archiveresult_set.filter(plugin=plugins[4]).update(output_json={"retry_reason": "Too Many Requests"})
    Snapshot.objects.filter(pk=partial.pk).update(modified_at=old)
    tick(set(), active_ids=[partial.pk])
    assert Snapshot.objects.get(url=partial.url, status="queued").retry_at == old + timedelta(days=4)
    retry_rule.refresh_from_db()
    assert retry_rule.num_uses_failed == 0, retry_rule.last_response
    print("Verified eight retries")
    """)
    result = run_archivebox_cmd(["manage", "shell", "-c", script], cwd=initialized_archive)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Verified eight retries" in result.stdout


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
        signal="PERIODIC",
        enabled=True,
        actions=[
            {"type": "search", "query": "domain:sqlite.org ~url:forum ~modified_at__past_days:1"},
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
    for obsolete in (1, True):
        actions = [{"type": "search", "query": "status:sealed", "periodic": obsolete}, payload["actions"][1]]
        response = post(admin_client, "save/", {**payload, "actions": actions})
        assert response.status_code == 200, response.content
        hook.refresh_from_db()
        assert hook.signal == "PERIODIC" and hook.query == "status:sealed"
    for invalid in (
        {"actions": [{"type": "search", "query": "status:sealed"}, {"type": "unknown"}]},
        {"actions": [{"type": "search"}, payload["actions"][1]]},
        {"actions": [payload["actions"][1]]},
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
        created_by_id=-1,
        extra_metadata={"label": "ignored"},
        actions=[
            {"type": "search", "query": "url:forum", "periodic": True},
            {"type": "add_tags", "add_tags": "discussion", "extra_metadata": 42},
        ],
    )
    response = post(admin_client, "save/", payload)
    assert response.status_code == 200, response.content
    rule = Rule.objects.get(pk=response.json()["hook"]["id"])
    assert rule.created_by == admin_user and rule.signal == "CAPTURE_COMPLETED"
    assert rule.actions == payload["actions"]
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
        initial_rules = db.execute("SELECT name FROM api_outboundwebhook ORDER BY name").fetchall()
        # Save with the real token field so rollback sees the encrypted value.
        run_archivebox_cmd(
            [
                "manage",
                "shell",
                "-c",
                f"from archivebox.api.models import Rule; Rule.objects.filter(name='🛑 Stalled-snapshot-cleanup').update(**{edit!r})",
            ],
            cwd=initialized_archive,
            check=True,
        )
        fields = "SELECT actions, enabled, auth_token, headers FROM api_outboundwebhook"
        edited = db.execute(fields + " WHERE name='🛑 Stalled-snapshot-cleanup'").fetchone()
        assert edited and "status:started" in edited[0]
        if "auth_token" in edit:
            assert edited[2] and "webhook-editor-regression" not in edited[2]
        # Compare the data-only rule migrations with their own schema.
        # Rolling back 0011 also removes the API key grants and restricted flag.
        run_archivebox_cmd(["manage", "migrate", "api", "0010", "--noinput"], cwd=initialized_archive, check=True)
        rules_schema = schema(db)
        assert rules_schema != before
        run_archivebox_cmd(["manage", "migrate", "api", "0007", "--noinput"], cwd=initialized_archive, check=True)
        assert schema(db) == rules_schema
        assert db.execute(fields).fetchall() == [edited]
        run_archivebox_cmd(["manage", "migrate", "--noinput"], cwd=initialized_archive, check=True)
        assert schema(db) == before
        assert db.execute(fields + " WHERE name='🛑 Stalled-snapshot-cleanup'").fetchall() == [edited]
        assert db.execute("SELECT name FROM api_outboundwebhook ORDER BY name").fetchall() == initial_rules
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_discovery_rules_filter_children_and_can_be_disabled_individually(initialized_archive):
    from textwrap import dedent

    script = dedent("""
    import asyncio
    from django.contrib.auth import get_user_model
    from django.test import Client
    from archivebox.api.models import Rule
    from archivebox.crawls.models import Crawl
    from archivebox.workers.runner import CrawlRunner

    user = get_user_model().objects.create_superuser(username="collector", password="testpassword")
    client = Client()
    client.force_login(user)
    samples = {
        "GitHub-Actions-job-logs": "https://github.com/ArchiveBox/ArchiveBox/actions/runs/12405200848/job/34631629818",
        "GitHub-comparisons": "https://github.com/AkihiroSuda/gosocialcheck/compare/v0.1.3...v0.2.0",
        "Amazon-ads": "https://www.amazon.com/sspa/click?spc=123",
        "Amazon-recommendations": "https://www.amazon.com/dp/0140328726/ref=pd_sbs_1?pd_rd_r=123",
        "citation-redirects": "https://linkinghub.elsevier.com/servlet/linkout?dbid=16&doi=10.1016/j.beproc.2010.11.007",
        "Google-Scholar-lookups": "https://scholar.google.com/scholar_lookup?doi=10.1016/j.beproc.2010.11.007",
    }
    pages = [
        "https://github.com/ArchiveBox/ArchiveBox/actions/runs/12405200848",
        "https://github.com/ArchiveBox/ArchiveBox/discussions/1933",
        "https://github.com/ArchiveBox",
        "https://www.amazon.com/dp/0140328726",
        "https://doi.org/10.1016/j.beproc.2010.11.007",
        "https://scholar.google.com/citations?user=qc6CJjYAAAAJ",
        "https://scholar.google.com/scholar?q=web+archiving",
    ]

    def start():
        crawl = Crawl.objects.create(urls=samples["GitHub-comparisons"], created_by=user, max_depth=1,
            config={"URL_DENYLIST": "archive.org", "DISCOVERED_URL_DENYLIST": "docs.archivebox.io",
                    "ONLY_NEW": False, "CRAWL_MAX_URLS": len(pages) + 1})
        # Inspect the discovery rules while the parent still accepts new children.
        runner = CrawlRunner(crawl)
        try:
            ids = asyncio.run(runner.load())
        finally:
            asyncio.run(runner.bus.destroy(clear=False))
        assert len(ids) == 1 and crawl.snapshot_set.get().url == crawl.urls
        assert not crawl.url_passes_filters("https://archive.org/", depth=1)
        assert not crawl.url_passes_filters("https://docs.archivebox.io/", depth=1)
        return crawl

    crawl = start()
    records = [{"url": url} for url in [*samples.values(), "https://archive.org/", *pages]]
    children = crawl.create_discovered_snapshots(crawl.snapshot_set.get(), records, depth=1)
    assert {child.url for child in children} == set(pages)
    assert crawl.snapshot_set.count() == len(pages) + 1
    assert all(crawl.url_passes_filters(url, depth=0) for url in samples.values())
    assert not any(crawl.url_passes_filters(url, depth=1) for url in samples.values())
    ad = "https://sponsored-ads.amazon.com/clk/123"
    assert crawl.url_passes_filters(ad, depth=0) and not crawl.url_passes_filters(ad, depth=1)

    for name, url in samples.items():
        rule = Rule.objects.get(name="🚫 Exclude-" + name, enabled=True)
        assert rule.actions[0]["type"] == "config_overrides" and rule.actions[0]["append"] is True
        response = client.post("/admin/rules/save/", {"id": str(rule.pk), "enabled": False},
            content_type="application/json", HTTP_HOST="admin.archivebox.localhost:5797")
        assert response.status_code == 200, response.content
        following = start()
        assert [link for link in samples.values() if following.url_passes_filters(link, depth=1)] == [url]
        assert following.url_passes_filters(ad, depth=1) == (name == "Amazon-ads")
        assert not crawl.url_passes_filters(url, depth=1)
        rule.enabled = True
        rule.save()
    """)
    run_archivebox_cmd(["manage", "shell", "-c", script], cwd=initialized_archive, check=True)
