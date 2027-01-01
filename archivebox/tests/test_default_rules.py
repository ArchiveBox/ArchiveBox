from datetime import timedelta

import pytest
from django.utils import timezone

from archivebox.api.models import Rule
from archivebox.core.models import Snapshot
from archivebox.crawls.models import Crawl
from archivebox.tests.conftest import run_archivebox_cmd


def test_initial_rules_survive_reinitialization(initialized_archive):
    def run(*args):
        return run_archivebox_cmd(list(args), cwd=initialized_archive, check=True).stdout

    check = "from archivebox.api.models import Rule; print(list(Rule.objects.filter(enabled=True).values_list('name', flat=True)))"
    initial = run("manage", "shell", "-c", check)
    assert all(
        name in initial
        for name in ("Stalled-snapshot-cleanup", "Auto-retry-failed-snapshots", "Tag-blocked-snapshots", "Set-depth-via-tags")
    )
    tags = run("manage", "shell", "-c", "from archivebox.core.models import Tag; print(list(Tag.objects.values_list('name', flat=True)))")
    assert "['depth=1']" in tags
    run(
        "manage",
        "shell",
        "-c",
        "from archivebox.api.models import Rule; from archivebox.core.models import Tag; "
        "Rule.objects.filter(name='🛑 Stalled-snapshot-cleanup').delete(); Rule.objects.filter(signal='BEFORE_QUEUE').delete(); "
        "from importlib import import_module; "
        "fixture = import_module('abx_plugins.plugins.chrome.app.fixtures'); "
        "from archivebox.plugins.discovery import get_rule_plugins; "
        "Rule.objects.filter(pk__in=get_rule_plugins()).delete(); "
        "Rule.objects.filter(signal='PERIODIC', name='↻ Auto-retry-failed-snapshots').update(name='Retry articles', enabled=False); "
        "Rule.objects.create(name=fixture.NAME, enabled=False, signal='UPDATE', ref=fixture.DEFAULTS['ref'], "
        "actions=[dict(type='add_tags', add_tags='custom')]); "
        "Tag.objects.filter(name='depth=1').delete()",
    )
    run("manage", "migrate", "api", "0009", "--noinput")
    run("init", "--quick")
    # Initialization must leave the collection exactly as the operator left it.
    state = (
        "from archivebox.api.models import Rule; from archivebox.core.models import Tag; "
        "custom = Rule.objects.get(name='🏷️ Tag-blocked-snapshots'); "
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
    from archivebox.plugins.discovery import get_plugin_apps
    outcomes = {"captcha", "captcha-solved", "captcha-failed"} if "twocaptcha" in get_plugin_apps() else set()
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
    ArchiveResult.objects.create(snapshot=active, plugin="screenshot", status="succeeded")
    writing = saved("https://www.python.org/", "started")
    writing.output_dir.mkdir(parents=True, exist_ok=True)
    (writing.output_dir / "index.jsonl").touch()
    failed = saved("https://www.djangoproject.com/")
    failed.add_tag_ids([Tag.get_or_create_by_name(tag)[0].pk for tag in outcomes])
    Snapshot.objects.filter(pk=failed.pk).update(notes="Save the release notes", modified_at=old)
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
    ArchiveResult.objects.create(snapshot=repeated, plugin="singlefile", status="failed")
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
            assert "singlefile" in history[0]["reason"] and "wget" in history[1]["reason"], history
            scoped = client.get("/progress.json", {"snapshot_id": str(current.pk)}).json()["active_crawls"][0]
            assert "retry_history" not in scoped and "retry_history" not in scoped["active_snapshots"][0]
        previous = current
        assert attempts.count() == attempt + 1
        ArchiveResult.objects.create(snapshot=current, plugin="wget", status="failed")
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
    ArchiveResult.objects.create(snapshot=recovered, plugin="wget", status="succeeded", output_size=512)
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
    ArchiveResult.objects.create(snapshot=manual, plugin="wget", status="failed")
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


def test_blocked_snapshots(initialized_archive):
    from textwrap import dedent

    script = dedent(r"""
    from archivebox.api.models import Rule
    from datetime import timedelta
    from django.utils import timezone
    from archivebox.api.snapshot_rules import matching_snapshots, tick
    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.crawls.models import Crawl
    from archivebox.machine.models import Machine, Process

    rule = Rule.objects.get(name="🏷️ Tag-blocked-snapshots", signal="CAPTURE_COMPLETED", enabled=True)
    rule.full_clean()
    search, action = rule.actions
    assert search["type"] == "search" and "periodic" not in search
    assert action == {"type": "add_tags", "add_tags": "blocked"}
    crawl = Crawl.objects.create(urls="https://doi.org/10.1016/S1045-926X(05)80012-6", tags_str="research")
    old = Snapshot.objects.create(crawl=crawl, url=crawl.urls, title="Just a moment...", status="sealed", retry_at=None)
    tick(set())
    assert not old.tags.filter(name="blocked").exists()

    def capture(url, expected, *, title="", output="", final="", plugin="chrome", rendered="", progress="", metadata=None):
        snapshot = Snapshot.objects.create(crawl=Crawl.objects.create(urls=url, tags_str="research"), url=url, title=title)
        if rendered:
            ArchiveResult.objects.create(snapshot=snapshot, plugin="title", status="succeeded", output_str=rendered)
        if output or final:
            process = None
            if final:
                metadata = {"status": 200, "final_url": final, **(metadata or {})}
            if progress:
                process = Process.objects.create(machine=Machine.current(), stderr=progress)
            status = "succeeded" if final or plugin == "headers" or output == "1 captcha solved" else "failed"
            ArchiveResult.objects.create(
                snapshot=snapshot, plugin=plugin, hook_name="on_Snapshot__30_chrome_navigate" if plugin == "chrome" else plugin,
                process=process, status=status, output_str=output or "page loaded http=200", output_json=metadata,
            )
        assert snapshot.seal()
        tags = set(snapshot.tags.values_list("name", flat=True))
        from archivebox.plugins.discovery import get_plugin_apps
        expected_tags = {"blocked", "research"} if expected else {"research"}
        if "twocaptcha" in get_plugin_apps() and plugin == "twocaptcha" and output == "1 captcha solved":
            expected_tags.update({"captcha", "captcha-solved"})
        assert tags == expected_tags, (url, tags)
        return snapshot

    # A different hook from the same plugin cannot classify the main page.
    ordinary = Snapshot.objects.create(crawl=crawl, url="https://www.djangoproject.com/", title="Django")
    ArchiveResult.objects.create(snapshot=ordinary, plugin="chrome", hook_name="on_Snapshot__30_chrome_navigate",
        status="succeeded", output_str="page loaded http=200")
    ArchiveResult.objects.create(snapshot=ordinary, plugin="chrome", hook_name="on_Snapshot__01_chrome_tab.daemon.bg",
        status="failed", output_str="HTTP 403: document request failed", output_json={"status": 403})
    assert ordinary.seal() and not ordinary.tags.filter(name="blocked").exists()
    capture(crawl.urls, True, title="Checking your browser before accessing | OpenReview")
    doi = capture(crawl.urls, True, title="Just a moment...", output="HTTP 403: document request failed")
    # The editable Auto-retry action drops only the previous attempt’s label.
    Snapshot.objects.filter(pk=doi.pk).update(modified_at=timezone.now() - timedelta(days=5))
    tick(set())
    recovered = Snapshot.objects.get(url=crawl.urls, status="queued")
    assert set(recovered.tags.values_list("name", flat=True)) == {"research", "retry", "retries=1"}
    # A failed attempt may be replaced before this snapshot is sealed.
    navigation = ArchiveResult.objects.create(snapshot=recovered, plugin="chrome", hook_name="on_Snapshot__30_chrome_navigate",
        status="failed", output_str="HTTP 403: document request failed")
    headers = ArchiveResult.objects.create(snapshot=recovered, plugin="headers", status="succeeded",
        output_str="headers/headers.json", output_json={"status": 429})
    headers.output_json = {"status": 200}
    headers.save()
    navigation.status, navigation.output_str = "succeeded", "page loaded http=200"
    navigation.save()
    ArchiveResult.objects.create(snapshot=recovered, plugin="title", status="succeeded", output_str="ScienceDirect")
    assert recovered.seal()
    assert set(recovered.tags.values_list("name", flat=True)) == {"research", "retry", "retries=1"}
    assert doi.tags.filter(name="blocked").exists()
    for code in (200, 429, 503):
        capture(f"https://httpbingo.org/status/{code}", code in (429, 503), plugin="headers", output="headers/headers.json", metadata={"status": code})
    # Saving a title and screenshot of a throttle page is common. A plain
    # 503 should still use the ordinary plugin-count thresholds.
    for code, hint in ((429, True), (503, True), (429, False), (503, False)):
        url = f"https://httpbingo.org/status/{code}?hint={int(hint)}"
        past = timezone.now() - timedelta(days=5)
        metadata = {"status": code, "retry_at": past.isoformat()} if hint else None
        limited = capture(url, True, output="Server cooldown" if hint else f"HTTP {code}: document request failed",
                          rendered="Try again later", metadata=metadata)
        ArchiveResult.objects.create(snapshot=limited, plugin="screenshot", status="succeeded", output_size=42000)
        tick(set(), active_ids=[limited.pk])
        assert not Snapshot.objects.filter(url=url, status="queued").exists()
        Snapshot.objects.filter(pk=limited.pk).update(modified_at=past, downloaded_at=past)
        tick(set(), active_ids=[limited.pk])
        if code == 503 and not hint:
            assert not Snapshot.objects.filter(url=url, status="queued").exists()
            continue
        retry = Snapshot.objects.get(url=url, status="queued")
        assert set(retry.tags.values_list("name", flat=True)) == {"research", "retry", "retries=1"}
        assert retry.retry_at == past + timedelta(days=4)
    for code in (400, 403, 429, 451, 499, 500, 503, 599):
        capture(f"https://httpbin.org/status/{code}", True, output=f"HTTP {code}: document request failed")
    for title in ("Just a moment...", "Error: DOI Not Found", "HTTP 403 Forbidden", "Security Verification", "DataDome CAPTCHA",
                  "Attention Required! | Cloudflare", "Error 404 (Not Found)!!1", "Verifying your browser | OpenReview",
                  "Checking your browser - reCAPTCHA", "Bloomberg - Are you a robot?", "Login • Instagram",
                  "Log in or sign up to view", "Sign in to CERN", "Page not found – Home | CERN"):
        capture(crawl.urls, True, title=title)
    for path in ("login", "log-in", "sign-in", "signin", "signing", "auth/realms/cern/login-actions/authenticate"):
        capture("https://home.cern/news", True, final=f"https://auth.cern.ch/{path}?next=/news")
    for path in ("author", "articles/login-security", "search?q=/auth", "docs#examples/login"):
        capture("https://archivebox.io/", False, final=f"https://docs.archivebox.io/{path}")
    capture("https://github.com/login", False, final="https://github.com/login")
    capture("https://news.ycombinator.com/", False, title="Cloudflare is free of CAPTCHAs; Turnstile is free for everyone",
            plugin="archivedotorg", output="Archive.org returned HTTP 520")
    capture("https://www.youtube.com/", False, title="YouTube", plugin="ytdlp", output="HTTP 403: document request failed")
    capture("https://news.sky.com/", True, rendered="Access Denied", final="https://news.sky.com/")
    capture("https://www.reuters.com/", True, title="reuters.com", output="HTTP 401: document request failed")
    capture("https://observablehq.com/", True, title="Vercel Security Checkpoint")
    capture("https://httpbin.org/status/503", True, output="Service unavailable", metadata={"status": 503})
    capture("https://httpbin.org/status/403", True, output="Error: net::ERR_HTTP_RESPONSE_CODE_FAILURE")
    capture(crawl.urls, True, output="Error: Current document did not settle during challenge")
    capture(crawl.urls, True, final=crawl.urls, output="page loaded http=200 (Cloudflare challenge unsolved)")
    # CAPTCHA and navigation retries can succeed after an earlier failure.
    # A solver success can also leave a verification page on screen.
    capture(crawl.urls, False, title="Just a moment...", rendered="ScienceDirect", final=crawl.urls,
            progress="HTTP 429: waiting 1000ms before one retry\nCloudflare challenge cleared after 1500ms\n")
    capture(crawl.urls, False, title="Just a moment...", rendered="ScienceDirect", final=crawl.urls,
            output="page loaded http=200 (Cloudflare challenge unsolved)")
    capture("https://openreview.net/", True, plugin="twocaptcha", output="1 captcha solved", rendered="Verifying your browser | OpenReview")
    capture("https://openreview.net/", False, plugin="twocaptcha", output="0 captchas solved", rendered="OpenReview")
    rule.refresh_from_db()
    # Only matches should incur the cost of a native tag action. Nonmatches
    # and retries must not launch an interpreter for classification.
    assert rule.num_uses_succeeded == 44 and rule.num_uses_failed == 0, (rule.num_uses_succeeded, rule.last_response)
    actions = Process.objects.filter(worker_type="rule", env__ARCHIVEBOX_RULE_ID=str(rule.pk))
    assert actions.count() == 44 and not actions.exclude(cmd__3="add_tags").exists()
    assert matching_snapshots(rule, Snapshot.objects.filter(pk=old.pk)).exists()
    rule.actions[0]["query"] = rule.query.replace("human verification", "custom verification")
    rule.full_clean()
    rule.save()
    capture("https://openreview.net/", False, title="Human Verification")
    capture("https://openreview.net/", True, title="Custom Verification")
    rule.enabled = False
    rule.save()
    capture("https://openreview.net/", False, title="Custom Verification")
    """)
    result = run_archivebox_cmd(["manage", "shell", "-c", script], cwd=initialized_archive)
    assert result.returncode == 0, f"{result.stdout}{result.stderr}"
