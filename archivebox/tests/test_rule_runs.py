# ci-runner: hosted
# ci-workers: 1

"""Use the Rules editor, a real collection and the same worker started by Save rule."""

import json
from pathlib import Path
import subprocess
import time

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import Client
from django.utils import timezone

from archivebox.api.models import Rule
from archivebox.api.rule_runs import runs
from archivebox.core.models import ArchiveResult, Folder, Snapshot, SnapshotTag, Tag
from archivebox.crawls.models import Crawl
from archivebox.machine.models import Process
from archivebox.api.snapshot_rules import tick
from archivebox.tests.test_orm_helpers import use_archivebox_db
from archivebox.tests.test_webhook_events import records
from archivebox.tests.test_webhook_views import BASE, HOST, post, webhook_input

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def editor(initialized_archive):
    with use_archivebox_db(initialized_archive):
        admin = get_user_model().objects.create(username="librarian", is_staff=True, is_superuser=True)
        client = Client()
        client.force_login(admin)
        yield client


@pytest.fixture
def captures(editor):
    # Public Cabbage captures. Keep only page fields and terminal plugin summaries.
    rows = json.loads((Path(__file__).parent / "fixtures/rules/cabbage.json").read_text())
    crawl = Crawl.objects.create(urls="\n".join(row["url"] for row in rows), status="sealed", retry_at=None)
    snapshots = []
    for row in rows:
        snapshot = Snapshot.objects.create(crawl=crawl, url=row["url"], title=row["title"], status="sealed", retry_at=None)
        for result in row["results"]:
            ArchiveResult.objects.create(snapshot=snapshot, **result)
        snapshots.append(snapshot)
    return snapshots


def save_rule(client, **fields):
    fields.setdefault("name", f"{fields['signal']} {Rule.objects.count()}")
    response = post(client, "save/", webhook_input(**fields))
    assert response.status_code == 200, response.content
    return response.json()["hook"]


def start_run(client, hook):
    response = post(client, "run/", {"id": hook["id"]})
    assert response.status_code == 202, response.content
    return response.json()["id"]


def wait_for_run(client, pk, expected="completed", timeout=45):
    deadline = time.monotonic() + timeout
    while True:
        response = client.get(BASE + f"runs/{pk}/", HTTP_HOST=HOST)
        assert response.status_code == 200, response.content
        run = response.json()
        # The checkpoint commits before the worker records its exit. Wait
        # for both without poll(), which can repair a missing exit itself.
        if run["status"] == expected and (job := runs().get(pk=pk)).status == "exited":
            assert job.exit_code == int(expected == "failed") and job.ended_at and job.retry_at is None
            return run
        assert run["status"] in ("running", "queued", "pausing", "cancelling", expected) and time.monotonic() < deadline, run
        time.sleep(0.1)


def test_plugin_rule_ownership(editor):
    from archivebox.plugins.discovery import get_rule_plugins

    plugins = get_rule_plugins()
    rule = Rule.objects.filter(pk__in=plugins).earliest("pk")
    name = rule.name
    rule.name = "Renamed default"
    rule.enabled = False
    rule.save()
    custom = Rule.objects.create(name=name, ref=rule.ref, signal=rule.signal, actions=rule.actions)
    default = Rule.objects.get(name="↻ Auto-retry-failed-snapshots")
    default.name = "Retry failed captures"
    default.save()
    response = editor.get(BASE + "data/", HTTP_HOST=HOST)
    assert response.status_code == 200
    owners = {row["id"]: row["plugin"] for row in response.json()["hooks"]}
    defaults = {row["id"] for row in response.json()["hooks"] if row["is_default"] and not row["plugin"]}
    assert default.is_default and str(default.pk) in defaults
    assert not custom.is_default and str(custom.pk) not in defaults
    assert len(defaults) == 3
    assert custom.plugin is None and owners[str(custom.pk)] is None
    assert rule.is_default and rule.plugin == owners[str(rule.pk)] == plugins[rule.pk]
    page = editor.get(BASE, HTTP_HOST=HOST).content.decode()
    assert 'id="sort-plugin"' in page
    for plugin in set(owners.values()) - {None}:
        assert f'href="https://plugins.archivebox.io/#{plugin}"' in page
        assert f"abx-output-icon--{plugin}" in page
    # Plugins can declare IDs before shipping their installation migration.
    # Check every installed row, including renamed defaults and custom copies.
    installed = {pk.hex for pk in Rule.objects.values_list("pk", flat=True)}
    assert set(owners) == installed
    assert {pk: owner for pk, owner in owners.items() if owner} == {pk.hex: name for pk, name in plugins.items() if pk.hex in installed}


def test_capture_outcomes_and_manual_retry(editor):
    from archivebox.machine.models import Machine, Process
    from archivebox.plugins.discovery import get_plugin_apps

    # A collection can still be using a bundle that predates the rules.
    installed = "twocaptcha" in get_plugin_apps()
    assert Rule.objects.filter(name__startswith="🏷️ Tag-captcha").count() == (3 if installed else 0)

    def capture(output, stderr="", *, expected=()):
        crawl = Crawl.objects.create(urls="https://openreview.net/", tags_str="research")
        snapshot = Snapshot.objects.create(crawl=crawl, url=crawl.urls)
        # Progress and errors share stderr. Stdout is reserved for JSONL records.
        process = Process.objects.create(machine=Machine.current(), stderr=stderr)
        ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin="twocaptcha",
            hook_name="on_Snapshot__14_twocaptcha.daemon.bg",
            process=process,
            output_str=output,
            status="failed",
        )
        assert snapshot.seal()
        assert set(snapshot.tags.values_list("name", flat=True)) == {"research"}.union(expected if installed else ())
        return snapshot

    for error in ("HTTP 503: document request failed", "Target closed", "Navigation timed out", "net::ERR_HTTP_RESPONSE_CODE_FAILURE"):
        capture(error, f"0 captchas detected\n{error}")
    capture("0 captchas solved", "1 captcha detected", expected={"captcha"})
    capture("2Captcha extension failed: HTTP 403", expected={"captcha"})
    failed = {"captcha", "captcha-failed"}
    targeted = capture("2Captcha extension failed: ERROR_CAPTCHA_UNSOLVABLE", expected=failed)
    assert targeted.schedule_plugin_run(["title"])
    assert set(targeted.tags.values_list("name", flat=True)) == {"research"}.union(failed if installed else ())
    assert targeted.schedule_plugin_run(["twocaptcha"])
    assert set(targeted.tags.values_list("name", flat=True)) == {"research"}
    capture("", stderr="ERROR: Error: 2Captcha extension failed: ERROR_TASK_TIMEOUT", expected=failed)
    mixed = capture(
        "",
        "1 captcha detected\n2 captchas solved\nERROR: Error: 2Captcha extension failed: ERROR_ZERO_BALANCE",
        expected=failed | {"captcha-solved"},
    )
    assert mixed.retry_failed_archiveresults() == 1
    assert set(mixed.tags.values_list("name", flat=True)) == {"research"}


def test_preview_backfill_and_future_captures(editor, captures):
    from archivebox.plugins.discovery import get_plugin_catalog

    hook = save_rule(
        editor,
        signal="CAPTURE_COMPLETED",
        enabled=True,
        actions=[
            {"type": "search", "query": 'title__iregex:"^(Page not found|Just a moment|Attention Required)"'},
            {"type": "add_tags", "add_tags": "flagged"},
        ],
    )
    expected = {s.url for s in captures if "github.com" not in s.url}
    before = SnapshotTag.objects.count()
    preview = post(editor, "preview/", {"id": hook["id"]})
    assert preview.status_code == 200, preview.content
    assert {row["payload"]["url"] for row in preview.json()["objects"]} == expected
    assert post(Client(), "run/", {"id": hook["id"]}).status_code == 302
    assert preview.json()["count"] == 4 and preview.json()["complete"]
    assert SnapshotTag.objects.count() == before
    done = wait_for_run(editor, start_run(editor, hook))
    assert done["matched"] == done["succeeded"] == 4 and done["failed"] == 0
    assert set(Snapshot.objects.filter(tags__name="flagged").values_list("url", flat=True)) == expected
    assert not records(Rule.objects.get(pk=hook["id"])).exists()
    # A plugin can capture a complete HTTP exchange even when the page
    # returns an error. Other plugins' status fields belong to their own result.
    first, other = sorted(name for name in get_plugin_catalog().keys() if name.isalpha())[:2]
    for snapshot, code in zip(captures[1:4], (429, 200, 200)):
        ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin=first,
            status="succeeded",
            output_json={"status": code},
        )
    ArchiveResult.objects.create(snapshot=captures[3], plugin=other, status="failed", output_json={"status": 429})
    for query, expected_id in [
        (f"{first}__status:429", captures[1].pk),
        (f'{first}__status__regex:"^[45][0-9]{{2}}$"', captures[1].pk),
        (f"{other}__status:429", captures[3].pk),
    ]:
        response = post(
            editor,
            "preview/",
            webhook_input(
                signal="CAPTURE_COMPLETED",
                actions=[{"type": "search", "query": query}, {"type": "add_tags", "add_tags": "flagged"}],
            ),
        )
        assert response.status_code == 200, response.content
        assert [item["id"] for item in response.json()["objects"]] == [str(expected_id)]
    fresh = Snapshot.objects.create(crawl=Crawl.objects.create(urls=captures[1].url), url=captures[1].url, title=captures[1].title)
    assert fresh.seal() and fresh.tags.get().name == "flagged"
    # A second search can exclude previously processed records, including the new one.
    empty = save_rule(
        editor,
        signal="CAPTURE_COMPLETED",
        actions=[
            {"type": "search", "query": 'title__iregex:"^Just a moment" ~tags__name__exact:flagged'},
            {"type": "add_tags", "add_tags": "review"},
        ],
    )
    no_matches = post(editor, "preview/", {"id": empty["id"]}).json()
    assert no_matches["objects"] == [] and no_matches["count"] == 0 and no_matches["complete"]
    run = wait_for_run(editor, start_run(editor, empty))
    assert run["matched"] == run["succeeded"] == run["failed"] == 0
    assert not Tag.objects.filter(name="review").exists()


def test_wildcard_inputs_and_ordered_actions_match_live_events(editor):
    # Keep both folder entries in the five-item Preview even with default Smart Folders.
    url = "https://doi.org/10.1016/S1045-926X(05)80012-6"
    item = Snapshot.objects.create(url=url, crawl=Crawl.objects.create(urls=url))
    tags = [Tag.objects.create(name=name) for name in ("papers", "research")]
    hook = save_rule(
        editor,
        signal="TAGGED",
        tag_id="*",
        enabled=True,
        actions=[
            {"type": "python", "code": "import json,sys; print(json.dumps(json.load(sys.stdin)))"},
            {"type": "shell", "command": "cat"},
        ],
    )
    rule = Rule.objects.get(pk=hook["id"])
    item.tags.add(*tags)
    live = [json.loads(row.stdout) for row in records(rule)]
    assert len(live) == 4 and live[::2] == live[1::2]
    preview = post(editor, "preview/", {"id": hook["id"]}).json()["objects"]
    assert [row["payload"] for row in preview] == live[::2]
    assert [row["payload"]["tag_name"] for row in preview] == ["papers", "research"]
    done = wait_for_run(editor, start_run(editor, hook))
    assert done["matched"] == done["succeeded"] == 2
    assert [json.loads(row.stdout) for row in records(rule)] == live * 2
    parent = Folder.objects.create(name="Journals")
    child = Folder.objects.create(name="Neuroscience", parent=parent)
    Folder.move_snapshots(Snapshot.objects.filter(pk=item.pk), child.pk)
    folder = save_rule(editor, signal="FOLDER_ENTERED", folder_id="*", actions=[{"type": "shell", "command": 'echo "$4"'}])
    preview = post(editor, "preview/", {"id": folder["id"]}).json()["objects"]
    matches = {(row["id"], row["payload"]["folder_id"]) for row in preview}
    assert {(str(item.pk), str(parent.pk)), (str(item.pk), str(child.pk))} <= matches
    done = wait_for_run(editor, start_run(editor, folder))
    ids = [row.stdout.strip() for row in records(Rule.objects.get(pk=folder["id"]))]
    assert str(parent.pk) in ids and str(child.pk) in ids and len(ids) == done["matched"]


def test_lifecycle_status_and_http_interpolation(editor, captures, httpserver):
    crawl = captures[0].crawl
    waiting = Crawl.objects.create(urls="https://www.djangoproject.com/")
    url = httpserver.url_for("/collections/" + str(crawl.pk))
    hook = save_rule(
        editor,
        ref="archivebox.crawls.models.Crawl",
        signal="COMPLETED",
        enabled=True,
        actions=[
            {
                "type": "http_request",
                "endpoint": httpserver.url_for("/collections/") + "{{id}}",
                "headers": {"X-Event": "{{event}}"},
                "body": {"status": "{{object.status}}", "depth": "{{max_depth}}"},
            },
        ],
    )
    request = {"status": "sealed", "depth": crawl.max_depth}
    httpserver.expect_oneshot_request(
        "/collections/" + str(crawl.pk),
        method="POST",
        headers={"X-Event": "COMPLETED"},
        json=request,
    ).respond_with_json({"ok": True})
    preview = post(editor, "preview/", {"id": hook["id"]}).json()["objects"]
    assert [r["id"] for r in preview] == [str(crawl.pk)]
    assert preview[0]["actions"][0]["endpoint"] == url and preview[0]["actions"][0]["body"] == request
    assert not httpserver.log
    assert wait_for_run(editor, start_run(editor, hook))["succeeded"] == 1
    httpserver.expect_oneshot_request(
        "/collections/" + str(waiting.pk),
        method="POST",
        headers={"X-Event": "COMPLETED"},
        json=request,
    ).respond_with_json({"ok": True})
    waiting.status = "sealed"
    waiting.save()
    assert len(httpserver.log) == 2
    assert [p.exit_code for p in records(Rule.objects.get(pk=hook["id"]))] == [0, 0]
    ArchiveResult.objects.create(snapshot=captures[0], plugin="pdf", status="started")
    result = save_rule(
        editor,
        ref="archivebox.core.models.ArchiveResult",
        signal="CAPTURE_COMPLETED",
        actions=[{"type": "shell", "command": "cat"}],
    )
    expected = ArchiveResult.objects.exclude(status="started").count()
    preview = post(editor, "preview/", {"id": result["id"]}).json()
    assert preview["count"] == expected and preview["complete"] and len(preview["objects"]) == 5
    done = wait_for_run(editor, start_run(editor, result))
    assert done["matched"] == done["succeeded"] == expected
    assert expected > 5


def test_depth_and_before_capture_apply_only_to_eligible_records(editor, captures):
    depth = Rule.objects.get(name__contains="Set-depth-via-tags")
    depth.enabled = False
    depth.save()
    captures[0].tags.add(Tag.objects.get(name="depth=1"))
    done = wait_for_run(editor, start_run(editor, {"id": str(depth.pk)}))
    assert done["matched"] == done["succeeded"] == 1
    seed = Snapshot.objects.get(status="queued")
    assert seed.url == captures[0].url and seed.crawl.max_depth == 1 and seed.crawl.config["ONLY_NEW"] is True
    rule = save_rule(editor, signal="BEFORE_CAPTURE", actions=[{"type": "disable_plugins", "disable_plugins": ["pdf"]}])
    before = [s.config for s in captures]
    assert wait_for_run(editor, start_run(editor, rule))["succeeded"] == 1
    seed.refresh_from_db()
    assert "pdf" not in seed.config["PLUGINS"].split(",")
    assert [Snapshot.objects.get(pk=s.pk).config for s in captures] == before
    for args in (
        dict(signal="UNTAGGED", tag_id="*"),
        dict(signal="FOLDER_LEFT", folder_id="*"),
        dict(signal="DELETE", actions=[{"type": "shell", "command": "cat"}]),
    ):
        unavailable = save_rule(editor, **args)
        assert post(editor, "run/", {"id": unavailable["id"]}).status_code == 400


def test_follow_issue_links_once_and_skip_job_logs(editor):
    url = "https://github.com/ArchiveBox/ArchiveBox/issues"
    listing = Snapshot.objects.create(url=url, crawl=Crawl.objects.create(urls=url, max_depth=0))
    hook = save_rule(
        editor,
        signal="CAPTURE_COMPLETED",
        enabled=True,
        actions=[
            {"type": "search", "query": "domain:github.com url__iendswith:/issues crawl__max_depth__exact:0"},
            {"type": "new_crawl", "max_depth": 1, "only_new": True},
        ],
    )
    assert listing.seal()
    seed = Snapshot.objects.exclude(pk=listing.pk).get()
    assert seed.url == url and seed.crawl.max_depth == 1 and seed.crawl.config["ONLY_NEW"]
    # A new crawl starts at depth zero again. Checking max_depth prevents
    # the new seed from starting a fresh crawl every time it finishes.
    assert seed.seal()
    assert Snapshot.objects.count() == 2
    assert [r["id"] for r in post(editor, "preview/", {"id": hook["id"]}).json()["objects"]] == [str(listing.pk)]
    exclude = Rule.objects.get(name__contains="Exclude-GitHub-Actions-job-logs")
    assert wait_for_run(editor, start_run(editor, {"id": str(exclude.pk)}))["succeeded"] == 2
    seed.crawl.refresh_from_db()
    assert "actions" in seed.crawl.config["DISCOVERED_URL_DENYLIST"]


def test_rule_failure_timeout_and_recovery(editor, captures, blocking_http_server):
    # A hung service must release its socket and leave subsequent runs usable.
    hook = save_rule(
        editor,
        signal="CAPTURE_COMPLETED",
        actions=[
            {"type": "search", "query": "domain:castrio.me"},
            {"type": "http_request", "method": "GET", "endpoint": blocking_http_server.url},
            {"type": "add_tags", "add_tags": "delivered"},
        ],
    )
    run = start_run(editor, hook)
    assert blocking_http_server.request_started.wait(10)
    assert blocking_http_server.request_peer_closed(40)
    done = wait_for_run(editor, run)
    assert done["failed"] == 1 and done["succeeded"] == 0
    assert not Tag.objects.filter(name="delivered").exists()
    hook = save_rule(
        editor,
        signal="CAPTURE_COMPLETED",
        actions=[
            {
                "type": "python",
                "code": "import json,sys\nif json.load(sys.stdin)['title']=='Page not found': raise ValueError('Missing article')",
            },
            {"type": "add_tags", "add_tags": "reviewed"},
        ],
    )
    done = wait_for_run(editor, start_run(editor, hook))
    assert done["failed"] == 1 and done["succeeded"] == 5
    assert set(Snapshot.objects.filter(tags__name="reviewed")) == set(captures[1:])


@pytest.mark.parametrize(
    ("cleanup", "kind"),
    [
        (Process.cleanup_stale_running, "http_request"),
        (Process.cleanup_orphaned_workers, "http_request"),
        (Process.cleanup_orphaned_workers, "python"),
    ],
)
def test_rule_worker_recovery(editor, captures, initialized_archive, blocking_http_server, cleanup, kind):
    from archivebox.tests.conftest import run_archivebox_cmd

    url = blocking_http_server.url
    request = (
        {"type": kind, "code": f"from urllib.request import urlopen; print(urlopen({url!r}).read())"}
        if kind == "python"
        else {"type": kind, "method": "GET", "endpoint": url}
    )
    hook = save_rule(
        editor,
        signal="CAPTURE_COMPLETED",
        actions=[
            {"type": "search", "query": "domain:castrio.me"},
            request,
        ],
    )
    # Let the initiating command exit while the worker is still serving the rule.
    script = f"""
from archivebox.api.models import Rule
from archivebox.api.rule_runs import launch
launch(Rule.objects.get(pk="{hook["id"]}"))
"""
    result = run_archivebox_cmd(["manage", "shell", "-c", script], cwd=initialized_archive)
    assert result.returncode == 0, result.stderr
    assert blocking_http_server.request_started.wait(10)
    job = runs().get()
    child = job.proc
    assert child and job.parent and not job.parent.is_running
    action = records(Rule.objects.get(pk=hook["id"])).get()
    assert action.parent_id == job.pk
    cleanup()
    job.refresh_from_db()
    action.refresh_from_db()
    assert job.status == action.status == "running"
    if kind == "python":
        assert action.proc and action.pid != job.pid
        blocking_http_server.release_response.set()
        assert wait_for_run(editor, job.pk)["succeeded"] == 1
        action.refresh_from_db()
        assert action.status == "exited" and action.exit_code == 0
        return

    child.kill()
    child.wait(timeout=10)
    assert blocking_http_server.request_peer_closed(10)
    cleanup()
    job.refresh_from_db()
    action.refresh_from_db()
    assert action.status == "exited" and action.exit_code == 1
    assert job.stdout and json.loads(job.stdout)["rule_id"] == hook["id"]
    assert job.status == "exited" and job.exit_code == 1 and job.ended_at and job.retry_at is None
    assert wait_for_run(editor, job.pk, "failed")["error"] == "Worker exited before completion."


def test_slow_and_invalid_search_do_not_apply_actions(editor, captures):
    invalid = webhook_input(
        signal="UPDATE",
        actions=[{"type": "search", "query": 'notes__iregex:"["'}, {"type": "add_tags", "add_tags": "incorrect"}],
    )
    assert post(editor, "preview/", invalid).status_code == 400
    assert post(editor, "save/", invalid).status_code == 400
    Snapshot.objects.filter(pk=captures[-1].pk).update(notes="a" * 3000 + "!")
    hook = save_rule(
        editor,
        signal="UPDATE",
        actions=[{"type": "search", "query": 'notes__iregex:"^(a|aa)+$"'}, {"type": "add_tags", "add_tags": "incorrect"}],
    )
    assert post(editor, "preview/", {"id": hook["id"]}).status_code == 400
    run = wait_for_run(editor, start_run(editor, hook), "failed", timeout=15)
    assert run["error"] and not Tag.objects.filter(name="incorrect").exists()
    assert editor.get(BASE + "data/", HTTP_HOST=HOST).status_code == 200

    broken = Rule.objects.get(pk=hook["id"])
    broken.enabled = True
    broken.save()
    save_rule(
        editor,
        signal="UPDATE",
        enabled=True,
        actions=[{"type": "search", "query": "domain:github.com"}, {"type": "add_tags", "add_tags": "reviewed"}],
    )
    item = captures[3]
    item.notes = "a" * 3000 + "!"
    item.save()
    broken.refresh_from_db()
    assert broken.num_uses_failed and item.tags.get().name == "reviewed"


def test_periodic_and_manual_tag_batches(editor, captures, initialized_archive):
    hook = save_rule(
        editor,
        signal="PERIODIC",
        enabled=True,
        actions=[
            {"type": "search", "query": "domain:doi.org"},
            {"type": "add_tags", "add_tags": "research, review"},
        ],
    )
    rule = Rule.objects.get(pk=hook["id"])
    preview = post(editor, "preview/", {"id": hook["id"]}).json()
    assert preview["count"] == 2 and {row["payload"]["event"] for row in preview["objects"]} == {"PERIODIC"}
    assert not Snapshot.objects.filter(tags__name="review").exists()
    seen = set()
    tick(seen)
    tick(seen)
    rule.refresh_from_db()
    papers = {s for s in captures if "doi.org" in s.url}
    assert rule.num_uses_succeeded == len(papers) >= 2
    assert set(Snapshot.objects.filter(tags__name="review")) == papers
    assert not records(rule).exists()
    remove = save_rule(
        editor,
        signal="UPDATE",
        actions=[
            {"type": "search", "query": "tags__name__exact:review"},
            {"type": "remove_tags", "remove_tags": "REVIEW"},
        ],
    )
    process_id = start_run(editor, remove)
    done = wait_for_run(editor, process_id)
    assert done["succeeded"] == len(papers)
    assert not Snapshot.objects.filter(tags__name="review").exists()
    assert set(Snapshot.objects.filter(tags__name="research")) == papers

    # The saved command is visible to an operator. Running it again in a new
    # interpreter must never take ownership of the original worker's row.
    job = runs().get(pk=process_id)
    assert job.parent and job.parent.pid != job.pid and job.parent.machine_id == job.machine_id
    result = subprocess.run(job.cmd, cwd=initialized_archive, capture_output=True, timeout=30)
    assert result.returncode == 1 and b"Process does not belong to this rule run" in result.stderr, result.stderr
    job.refresh_from_db()
    assert job.status == "exited" and job.exit_code == 0 and job.ended_at and job.retry_at is None
    assert json.loads(job.stdout) == {key: value for key, value in done.items() if key != "id"}


def test_million_matches_pause_resume_and_cancel(editor, captures):
    # As in test_cli_list_large, seed SQLite in one statement. Keep the actual
    # Cabbage title and URL prefix, varying the path and timestamp per record.
    sample = captures[3]
    now = connection.ops.adapt_datetimefield_value(timezone.now())
    with connection.cursor() as cursor:
        cursor.execute(
            """
        WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM seq WHERE n<1000000)
        INSERT INTO core_snapshot (id,url,timestamp,title,bookmarked_at,created_at,modified_at,fs_version,crawl_id,config,
                                   depth,notes,num_uses_failed,num_uses_succeeded,status,output_size)
        SELECT printf('1%031x',n),%s || '/' || n,printf('9%031d',n),%s,%s,%s,%s,'0.9.0',%s,'{}',0,'',0,0,'sealed',0 FROM seq
        """,
            [sample.url, sample.title, now, now, now, str(sample.crawl_id).replace("-", "")],
        )
    hook = save_rule(
        editor,
        signal="CAPTURE_COMPLETED",
        actions=[
            {"type": "search", "query": 'url__istartswith:"' + sample.url + '/" ~tags__name__exact:reviewed'},
            {"type": "add_tags", "add_tags": "reviewed"},
        ],
    )
    preview = post(editor, "preview/", {"id": hook["id"]}).json()
    assert len(preview["objects"]) == 5 and not preview["complete"]
    assert 5 <= preview["count"] < 1_000_000
    run = start_run(editor, hook)
    path = f"runs/{run}/"
    deadline = time.monotonic() + 30
    while not (progress := editor.get(BASE + path, HTTP_HOST=HOST).json())["succeeded"]:
        assert progress["status"] == "running" and time.monotonic() < deadline, progress
        time.sleep(0.1)
    assert post(editor, path, {"action": "pause"}).status_code == 200
    paused = wait_for_run(editor, run, "paused")
    assert 0 < paused["succeeded"] < 1_000_000
    assert SnapshotTag.objects.filter(tag__name="reviewed").count() == paused["succeeded"]
    resumed = post(editor, path, {"action": "resume"})
    assert resumed.status_code == 200
    assert resumed.json()["succeeded"] == paused["succeeded"]
    done = wait_for_run(editor, resumed.json()["id"], timeout=180)
    assert done["succeeded"] == done["matched"] == 1_000_000 and not done["failed"]
    assert SnapshotTag.objects.filter(tag__name="reviewed").count() == 1_000_000
    assert not records(Rule.objects.get(pk=hook["id"])).exists()
    second = start_run(editor, hook)
    assert post(editor, f"runs/{second}/", {"action": "cancel"}).status_code == 200
    assert wait_for_run(editor, second, "cancelled")["succeeded"] == 0


def test_snapshot_search_and_new_crawl(editor, captures):
    url = "https://github.com/colombo-77/trapman"
    source = captures[0]
    result = source.archiveresult_set.get(status="failed")
    count = Snapshot.objects.count()
    hook = save_rule(
        editor,
        signal="CAPTURE_COMPLETED",
        enabled=True,
        actions=[
            {"type": "search", "query": f"archiveresult__{result.plugin}__noresults__output_json__has_key:final_url"},
            {"type": "new_crawl", "url": "{{output_json." + result.plugin + ".final_url}}", "max_depth": 0, "only_new": True},
        ],
    )
    # Only the completed Snapshot can start a crawl, even if another
    # plugin has already reported a different URL under the same key.
    source.archiveresult_set.filter(status="succeeded").update(output_json={"final_url": source.url})
    # A later hook from the same plugin can report unrelated metadata.
    later = source.archiveresult_set.get(status="noresults")
    source.archiveresult_set.filter(pk=result.pk).update(status="noresults", output_json={"final_url": url}, end_ts=timezone.now())
    source.archiveresult_set.filter(pk=later.pk).update(plugin=result.plugin, output_json={"status": 200}, end_ts=timezone.now())
    assert not Snapshot.objects.filter(url=url).exists()
    preview = post(editor, "preview/", {"id": hook["id"]}).json()["objects"]
    assert [row["id"] for row in preview] == [str(source.pk)]
    assert preview[0]["actions"][0]["url"] == url
    source.status = "started"
    source.save(update_fields=["status"])
    assert source.seal()
    seed = Snapshot.objects.get(url=url)
    assert seed.crawl.max_depth == 0 and seed.crawl.config["ONLY_NEW"] is True
    assert seed.crawl.persona_id == source.crawl.persona_id
    assert seed.crawl.created_by_id == source.crawl.created_by_id
    # ONLY_NEW checks URL existence even after a failed capture.
    ArchiveResult.objects.create(snapshot=seed, plugin=result.plugin, hook_name=result.hook_name, status="failed")
    assert seed.seal()
    assert wait_for_run(editor, start_run(editor, hook))["matched"] == 1
    assert Snapshot.objects.count() == count + 1 and Crawl.objects.count() == 2


@pytest.mark.parametrize(("only_new", "depth", "expected"), [(True, 0, 1), (True, 1, 2), (False, 0, 2)])
def test_new_crawl_seed(editor, only_new, depth, expected):
    url = "https://www.djangoproject.com/"
    source = Snapshot.objects.create(url=url, crawl=Crawl.objects.create(urls=url, config={"ONLY_NEW": not only_new}))
    save_rule(editor, signal="CAPTURE_COMPLETED", enabled=True, actions=[{"type": "new_crawl", "max_depth": depth, "only_new": only_new}])
    assert source.seal()
    assert Crawl.objects.count() == Snapshot.objects.filter(url=url).count() == expected
    if expected == 2:
        assert Snapshot.objects.exclude(pk=source.pk).get().crawl.config["ONLY_NEW"] is only_new


def test_before_capture_result_search(editor, captures):
    from datetime import timedelta

    from archivebox.api.webhook_events import emit_event
    from archivebox.personas.models import Persona

    source, other = captures[:2]
    result = source.archiveresult_set.get(status="succeeded")
    hook = save_rule(
        editor,
        signal="BEFORE_CAPTURE",
        enabled=True,
        actions=[
            {"type": "search", "query": f"status:sealed archiveresult__{result.plugin}__succeeded__end_ts__past_days:90"},
            {"type": "disable_plugins", "disable_plugins": [result.plugin]},
        ],
    )
    crawl = Crawl.objects.create(urls=source.url, config={"PLUGINS": result.plugin})
    seed = Snapshot.objects.create(crawl=crawl, url=source.url)
    # The right plugin succeeded too long ago. A recent failure on the same
    # page and a recent success on a different URL must not satisfy the rule.
    source.archiveresult_set.update(end_ts=timezone.now())
    source.archiveresult_set.filter(pk=result.pk).update(end_ts=timezone.now() - timedelta(days=91))
    other.archiveresult_set.update(end_ts=timezone.now())
    emit_event(seed, "BEFORE_CAPTURE")
    seed.refresh_from_db()
    assert "PLUGINS" not in seed.config
    assert not post(editor, "preview/", {"id": hook["id"]}).json()["objects"]
    source.archiveresult_set.filter(pk=result.pk).update(end_ts=timezone.now() - timedelta(days=89))
    # A first capture under another login or visibility must still run.
    for context in (
        {"persona": Persona.objects.create(name="personal")},
        {"created_by": get_user_model().objects.get(username="librarian")},
        {"config": {"PERMISSIONS": "public" if source.permissions != "public" else "private"}},
    ):
        separate = Snapshot.objects.create(url=source.url, crawl=Crawl.objects.create(urls=source.url, **context))
        emit_event(separate, "BEFORE_CAPTURE")
        separate.refresh_from_db()
        assert "PLUGINS" not in separate.config
    preview = post(editor, "preview/", {"id": hook["id"]}).json()["objects"]
    assert [row["id"] for row in preview] == [str(seed.pk)]
    emit_event(seed, "BEFORE_CAPTURE")
    seed.refresh_from_db()
    assert result.plugin not in seed.config["PLUGINS"].split(",")
