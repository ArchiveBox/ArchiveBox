from archivebox.tests import require
import asyncio

import pytest


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("permissions", "runtime"),
    [("public", "public"), ("unlisted", "public"), ("private", "public"), ("public", "private"), ("public", "unlisted")],
)
def test_wayback_uses_persisted_snapshot_permissions(permissions, runtime, wayback_server):
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl
    from abx_dl.events import MachineEvent, SnapshotEvent
    from archivebox.workers.runner import CrawlRunner

    crawl = Crawl.objects.create(
        urls="https://example.com/privacy-regression",
        created_by_id=get_or_create_system_user_pk(),
        config={"PLUGINS": "archivedotorg", "PERMISSIONS": "public", "ARCHIVEDOTORG_ENABLED": True},
    )
    snapshot = Snapshot.objects.create(url=crawl.urls, crawl=crawl, config={"PERMISSIONS": permissions})
    runner = CrawlRunner(
        crawl,
        snapshot_ids=[str(snapshot.id)],
        selected_plugins=["archivedotorg"],
        show_progress=False,
        config_overrides={"PERMISSIONS": runtime, "ARCHIVEDOTORG_ENABLED": True},
    )
    configs = []
    attempts = []
    runner.bus.on(SnapshotEvent, lambda event: attempts.append(event))
    runner.bus.on(MachineEvent, lambda event: configs.append(event) if event.config_type == "user" else None)
    asyncio.run(runner.run())
    snapshot.refresh_from_db()
    assert snapshot.permissions == permissions
    assert snapshot.status == "sealed"
    requests = [request for request, _response in wayback_server.log]
    public = permissions == runtime == "public"
    assert len(requests) == int(public)
    if public:
        from archivebox.machine.models import Process
        from archivebox.plugins.discovery import get_plugin_catalog

        if "PERMISSIONS" in get_plugin_catalog()["archivedotorg"].config.properties:
            hooks = [process for process in Process.objects.filter(process_type="hook") if "archivedotorg" in str(process.cmd)]
            assert hooks
            assert all(process.env.get("PERMISSIONS") == "public" for process in hooks)
    # Only the post-claim snapshot event can authorize submission. Matching
    # by value alone confuses the crawl defaults with that snapshot's policy.
    (attempt,) = attempts
    assert attempt.snapshot_id == str(snapshot.pk)
    assert [event.event_parent_id for event in configs] == [None, attempt.event_id]
    initial, projected = (require(event.config) for event in configs)
    assert initial["PERMISSIONS"] == runtime
    assert projected["PERMISSIONS"] == permissions
    assert projected["ARCHIVEDOTORG_ENABLED"] is public


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("key", ["ARCHIVEDOTORG_ENABLED", "SAVE_ARCHIVE_DOT_ORG"])
def test_wayback_public_opt_out_still_prevents_submission(key, wayback_server):
    import os
    import subprocess
    from archivebox.config.common import normalize_runtime_config
    from archivebox.plugins.discovery import get_plugin_catalog

    config = normalize_runtime_config({key: False})
    assert config["ARCHIVEDOTORG_ENABLED"] is False
    hook = get_plugin_catalog()["archivedotorg"].path / "on_Snapshot__00_archivedotorg.finite.bg.py"
    result = subprocess.run(
        ["uv", "run", "--no-sync", "python", str(hook), "--url=https://example.com/opt-out"],
        env={**os.environ, "PERMISSIONS": "public", "ARCHIVEDOTORG_ENABLED": "false"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "ARCHIVEDOTORG_ENABLED=False" in result.stdout
    assert wayback_server.log == []


@pytest.mark.django_db(transaction=True)
def test_wayback_refreshes_persisted_privacy_before_hooks(wayback_server):
    from abx_dl.events import MachineEvent
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl
    from archivebox.workers.runner import CrawlRunner

    crawl = Crawl.objects.create(
        urls="https://example.com/privacy-change",
        created_by_id=get_or_create_system_user_pk(),
        config={"PLUGINS": "archivedotorg", "PERMISSIONS": "public"},
    )
    snapshot = Snapshot.objects.create(url=crawl.urls, crawl=crawl)
    runner = CrawlRunner(crawl, selected_plugins=["archivedotorg"], show_progress=False)
    changed = []

    async def make_private_after_initial_config(event):
        if event.config_type == "user" and event.config.get("PERMISSIONS") == "public" and not changed:
            await Snapshot.objects.filter(pk=snapshot.pk).aupdate(config={"PERMISSIONS": "private"})
            changed.append(True)

    runner.bus.on(MachineEvent, make_private_after_initial_config)
    asyncio.run(runner.run())
    snapshot.refresh_from_db()
    assert changed == [True]
    assert snapshot.permissions == "private"
    assert snapshot.status == "sealed"
    assert wayback_server.log == []


@pytest.mark.django_db(transaction=True)
def test_prepared_payload_reloads_persisted_permissions():
    from asgiref.sync import async_to_sync
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl
    from archivebox.workers.runner import CrawlRunner

    crawl = Crawl.objects.create(urls="https://example.com/reload", created_by_id=get_or_create_system_user_pk())
    snapshot = Snapshot.objects.create(url=crawl.urls, crawl=crawl, config={"PERMISSIONS": "public"})
    runner = CrawlRunner(crawl, show_progress=False)
    try:
        async_to_sync(runner.load)()
        initial = async_to_sync(runner.snapshot_service.load_snapshot_payload)(str(snapshot.id), prepare=False)
        assert initial.snapshot.permissions == "public"
        Snapshot.objects.filter(pk=snapshot.pk).update(config={"PERMISSIONS": "private"})
        prepared = initial.prepare()
        assert prepared.snapshot.permissions == "private"
    finally:
        asyncio.run(runner.bus.destroy(clear=False))


@pytest.mark.django_db
def test_bulk_snapshot_creation_fetches_stored_permissions_once(admin_user):
    from uuid import UUID

    from django.db import connection

    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl

    private = Crawl.objects.create(created_by=admin_user, urls="https://www.rfc-editor.org/", config={"PERMISSIONS": "public"})
    Crawl.objects.filter(pk=private.pk).update(config={"PERMISSIONS": "private"})
    unlisted = Crawl.objects.create(created_by=admin_user, urls=private.urls, config={"PERMISSIONS": "unlisted"})
    unlisted.config = {"PERMISSIONS": "private"}
    default = Crawl.objects.create(created_by=admin_user, urls=private.urls)
    Crawl.objects.filter(pk=default.pk).update(config={})
    snapshots = [
        Snapshot(crawl=private, url="https://www.rfc-editor.org/rfc/rfc9110.html", timestamp="1920000000"),
        Snapshot(
            crawl_id=str(UUID(str(private.pk))),
            url="https://www.rfc-editor.org/rfc/rfc9293.html",
            timestamp="1920000001",
            config={"PERMISSIONS": "unknown"},
        ),
        Snapshot(crawl_id=unlisted.pk, url=unlisted.urls, timestamp="1920000002"),
        Snapshot(
            crawl=private,
            url="https://www.rfc-editor.org/rfc/rfc9113.html",
            timestamp="1920000003",
            config={"PERMISSIONS": " PUBLIC "},
        ),
        Snapshot(crawl_id=default.pk, url="https://www.rfc-editor.org/rfc/rfc8446.html", timestamp="1920000004"),
        Snapshot(crawl=unlisted, url="https://www.rfc-editor.org/rfc/rfc9111.html", timestamp="1920000005"),
    ]

    crawl_reads = 0

    def observe_crawl_reads(execute, sql, params, many, context):
        nonlocal crawl_reads
        if sql.lstrip().startswith("SELECT") and 'FROM "crawls_crawl"' in sql:
            crawl_reads += 1
        return execute(sql, params, many, context)

    with connection.execute_wrapper(observe_crawl_reads):
        Snapshot.objects.bulk_create(snapshots)

    assert list(
        Snapshot.objects.filter(pk__in=[snapshot.pk for snapshot in snapshots]).order_by("timestamp").values_list("permissions", flat=True),
    ) == [
        "private",
        "private",
        "unlisted",
        "public",
        "public",
        "unlisted",
    ]
    assert crawl_reads == 1


@pytest.mark.django_db
def test_nonpublic_snapshots_stay_private_in_mixed_crawls(admin_user, admin_client):
    from django.urls import reverse

    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl

    crawl = Crawl.objects.create(
        created_by=admin_user,
        urls="https://www.djangoproject.com/start/\nhttp://192.168.1.21/",
        config={"PERMISSIONS": "public"},
    )
    local = Snapshot.objects.create(url="http://192.168.1.21/", crawl=crawl)
    assert local.permissions == "private"
    Snapshot.objects.bulk_create(
        [
            Snapshot(url="http://[::1]/notes", timestamp="1920000021", crawl=crawl, config={"PERMISSIONS": "unlisted"}),
            Snapshot(url="https://www.djangoproject.com/start/", timestamp="1920000022", crawl=crawl),
        ],
    )
    assert Snapshot.objects.get(url="http://[::1]/notes").permissions == "private"
    public = Snapshot.objects.get(url="https://www.djangoproject.com/start/")
    assert public.permissions == "public"
    public.url = "http://localhost/settings"
    public.save(update_fields=["url"])
    public.refresh_from_db()
    assert public.permissions == "private"

    crawl.update_child_snapshot_permissions("private", "public")
    assert list(crawl.snapshot_set.values_list("permissions", flat=True)) == ["private"] * 3
    response = admin_client.post(
        reverse("admin:core_snapshot_set_permissions", args=[local.pk]),
        {"permissions": "public"},
        HTTP_HOST="admin.archivebox.localhost:5797",
    )
    assert response.status_code == 200
    assert response.json()["permissions"] == "private"
    local.refresh_from_db()
    assert local.permissions == "private"


@pytest.mark.django_db(transaction=True)
def test_local_plugin_cannot_drop_public_submission_restriction(initialized_archive):
    import json
    import shutil
    from pathlib import Path
    from abx_plugins import get_plugins_dir
    from archivebox.core.models import Snapshot
    from .conftest import cli_env, run_archivebox_cmd
    from .test_orm_helpers import use_archivebox_db

    # A collection-local installation replaces the entire bundled manifest.
    # Exercise the shipped hook with the policy absent from that local copy.
    plugin = initialized_archive / "custom_plugins" / "archivedotorg"
    shutil.copytree(Path(get_plugins_dir()) / plugin.name, plugin)
    path = plugin / "config.json"
    manifest = json.loads(path.read_text())
    del manifest["snapshot_permissions"]
    path.write_text(json.dumps(manifest))

    endpoint = manifest["properties"]["ARCHIVEDOTORG_SAVE_URL"]["default"]
    for permissions, url in (
        ("private", "https://spectrum.ieee.org/moon-radio-spectrum"),
        ("public", "https://ladybird.org/posts/windows-alpha/"),
    ):
        result = run_archivebox_cmd(
            ["add", "--plugins=archivedotorg", url],
            cwd=initialized_archive,
            env=cli_env(PERMISSIONS=permissions, ARCHIVEDOTORG_SAVE_URL=endpoint),
            timeout=120,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        with use_archivebox_db(initialized_archive):
            snapshot = Snapshot.objects.get(url=url)
            assert snapshot.status == "sealed"
            assert snapshot.permissions == permissions
            # Check the actual request sent by the hook. A site can decline
            # archiving after receiving the submission.
            logs = snapshot.archiveresult_set.filter(plugin=plugin.name).values_list("process__stderr", flat=True)
            requests = [line for log in logs if log for line in log.splitlines() if line.startswith("[archivedotorg] GET ")]
            assert requests == ([f"[archivedotorg] GET {endpoint}{url}"] if permissions == "public" else [])
            if permissions == "public":
                assert any("[archivedotorg] HTTP " in log for log in logs if log)
