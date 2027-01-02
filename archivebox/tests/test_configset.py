from datetime import timedelta

import pytest
from django.db.models.deletion import ProtectedError
from django.utils import timezone

from archivebox.machine.models import ConfigSet, Process

pytestmark = pytest.mark.django_db


def test_configset_records_runtime_and_resolves_saved_config(crawl):
    process = Process.current()
    root = ConfigSet.from_config({"TITLE_TIMEOUT": 10, "DELETE_AFTER": 0, "USE_COLOR": True}, created_from_label="env vars")
    source = ConfigSet.objects.create(parent=root, created_from=crawl, created_from_label="Crawl", config={"TITLE_TIMEOUT": 20})
    values = {"TITLE_TIMEOUT": 20, "USE_COLOR": 1, "EXTRA_CONTEXT": None, "PLUGINS": ""}
    child = ConfigSet.from_config(values, parent=source, created_from_label="hook overrides")
    sibling = ConfigSet.objects.create(parent=source, created_from_label="snapshot", config={"TITLE_TIMEOUT": 30})
    crawl.config = {"TITLE_TIMEOUT": 50}
    crawl.save(update_fields=["config"])

    child = ConfigSet.objects.get(pk=child.pk)
    assert child.pk.version == 7
    assert child.created_at.utcoffset() == timedelta(0)
    assert not hasattr(child, "modified_at")
    assert child.process == process
    assert child.machine == process.machine
    assert child.created_from is None
    assert child.parent.created_from == crawl
    assert child.parent.parent == root
    assert child.config == {"USE_COLOR": 1, "EXTRA_CONTEXT": None, "PLUGINS": ""}
    assert child.removed_keys == ["DELETE_AFTER"]
    assert child.get_config() == values
    assert type(child.get_config()["USE_COLOR"]) is int
    assert sibling.get_config() == {"TITLE_TIMEOUT": 30, "DELETE_AFTER": 0, "USE_COLOR": True}
    assert root.get_config() == {"TITLE_TIMEOUT": 10, "DELETE_AFTER": 0, "USE_COLOR": True}


def test_configset_source_deletion_preserves_history(crawl, django_user_model):
    user = django_user_model.objects.create_user(username="config-author")
    first = ConfigSet.objects.create(created_from=user, created_from_label="User", config={"TIMEOUT": 20})
    last = ConfigSet.objects.create(parent=first, created_from=crawl, created_from_label="Crawl", config={"PLUGINS": "title"})
    # Another process still needs the complete saved history after the
    # source disappears. Unreferenced capture history is tested separately.
    Process.objects.create(machine=first.machine, status="exited", config_set=last)
    assert ConfigSet.objects.get(pk=first.pk).created_from == user
    user.delete()
    first.refresh_from_db()
    assert first.created_from_id is None and first.created_from_type_id is None
    assert ConfigSet.objects.get(pk=last.pk).created_from == crawl
    type(crawl).objects.filter(pk=crawl.pk).delete()
    last.refresh_from_db()
    assert last.created_from_id is None and last.created_from_type_id is None
    assert last.created_from is None
    assert last.created_from_label == "Crawl"
    assert last.get_config() == {"TIMEOUT": 20, "PLUGINS": "title"}


def test_configset_is_append_only():
    row = ConfigSet.objects.create(created_from_label="Machine", config={"TIMEOUT": 10})
    row.config["TIMEOUT"] = 30
    with pytest.raises(ValueError, match="append-only"):
        row.save()
    with pytest.raises(ValueError, match="append-only"):
        ConfigSet.objects.filter(pk=row.pk).update(config={})
    with pytest.raises(ValueError, match="append-only"):
        ConfigSet.objects.bulk_update([row], ["config"])
    with pytest.raises(ValueError, match="append-only"):
        ConfigSet.objects.bulk_create([row], update_conflicts=True, update_fields=["config"], unique_fields=["id"])
    with pytest.raises(ValueError, match="append-only"):
        row.delete()
    with pytest.raises(ValueError, match="append-only"):
        ConfigSet.objects.all().delete()
    with pytest.raises(ProtectedError):
        row.process.delete()
    row.refresh_from_db()
    assert row.config == {"TIMEOUT": 10}


def test_configset_does_not_store_sensitive_config():
    row = ConfigSet.from_config({"SECRET_KEY": "private", "TITLE_TIMEOUT": 30}, created_from_label="env vars")
    row.refresh_from_db()
    assert row.config == {"TITLE_TIMEOUT": 30}
    assert row.get_config() == {"TITLE_TIMEOUT": 30}


def test_expired_process_referenced_by_configset_does_not_block_retention():
    row = ConfigSet.objects.create(created_from_label="env vars")
    due = timezone.now() - timedelta(minutes=2)
    Process.objects.filter(pk=row.process_id).update(status="exited", delete_at=due)
    other = Process.objects.create(machine=row.machine, status="exited", delete_at=due + timedelta(seconds=5))
    assert Process.delete_expired(batch_size=1, backfill_missing=False) == 1
    assert not Process.objects.filter(pk=other.pk).exists()
    assert Process.objects.filter(pk=row.process_id).exists()


def test_configset_cannot_be_reparented_or_resolve_unsaved_values():
    root = ConfigSet.objects.create(created_from_label="env vars", config={"TITLE_TIMEOUT": 30})
    other = ConfigSet.objects.create(created_from_label="Machine")
    root.config["TITLE_TIMEOUT"] = 100
    child = ConfigSet.from_config({"TITLE_TIMEOUT": 100}, created_from_label="Crawl", parent=root)
    assert child.config == {"TITLE_TIMEOUT": 100}
    with pytest.raises(ValueError, match="append-only"):
        other.children.add(child)
    child.refresh_from_db()
    assert child.parent == root
    assert child.get_config() == {"TITLE_TIMEOUT": 100}


def test_configset_source_process_is_distinct_from_writer():
    writer = Process.current()
    hook = Process.objects.create(machine=writer.machine, process_type="hook", status="exited")
    row = ConfigSet.objects.create(created_from_label="hook overrides", created_from=hook)
    row.refresh_from_db()
    assert row.process == writer
    assert row.created_from == hook
    hook.delete()
    row.refresh_from_db()
    assert row.process == writer
    assert row.created_from is None


def test_configset_rejects_ambiguous_history():
    with pytest.raises(ValueError, match="source label"):
        ConfigSet.objects.create(created_from_label=" ")
    with pytest.raises(ValueError, match="saved parent"):
        ConfigSet.objects.create(created_from_label="Crawl", parent=ConfigSet(created_from_label="Machine"))
    with pytest.raises(ValueError, match="Removed config keys"):
        ConfigSet.objects.create(created_from_label="Crawl", config={"TIMEOUT": None}, removed_keys=["TIMEOUT"])
    assert not ConfigSet.objects.exists()


def test_migrate_process_env_preserves_history_and_repeated_runs():
    from archivebox.machine.env_util import migrate_process_env
    from archivebox.machine.models import PROCESS_STDOUT_FILE_KEY

    machine = Process.current().machine
    shared = {"USER_AGENT": "ArchiveBox/0.9 " * 100, "TITLE_ENABLED": "True"}
    hooks = [
        Process.objects.create(
            machine=machine,
            process_type="hook",
            status="exited",
            env={**shared, "DELETE_AFTER": "0", "TIMEOUT": value, PROCESS_STDOUT_FILE_KEY: f"/tmp/{i}.log"},
        )
        for i, value in enumerate([None, False, 0, ""])
    ]
    running = Process.objects.create(machine=machine, process_type="hook", status="running", env=shared)
    assert migrate_process_env() == 4
    rows = Process.objects.filter(pk__in=[hook.pk for hook in hooks])
    assert rows.values("config_set_id").distinct().order_by().count() == 1
    config_set = rows.get(pk=hooks[0].pk).config_set
    assert config_set is not None
    assert config_set.config == shared
    assert config_set.created_from is None
    assert config_set.process == Process.current()
    assert Process.objects.get(pk=running.pk).config_set_id is None
    for hook in hooks:
        raw = rows.values_list("env", flat=True).get(pk=hook.pk)
        assert raw == {key: value for key, value in hook.env.items() if key not in shared}
        saved = rows.defer("env").get(pk=hook.pk)
        assert saved.env == hook.env
        assert type(saved.env["TIMEOUT"]) is type(hook.env["TIMEOUT"])
        saved.save()
        assert rows.values_list("env", flat=True).get(pk=hook.pk) == raw
    assert migrate_process_env() == 0
    assert ConfigSet.objects.count() == 1
    assert list(rows.values_list("config_set_id", flat=True)) == [config_set.pk] * len(hooks)


def test_migrate_process_env_keeps_non_object_json_and_continues(caplog):
    from archivebox.machine.env_util import migrate_process_env

    machine = Process.current().machine
    legacy = Process.objects.create(machine=machine, status="exited")
    Process.objects.filter(pk=legacy.pk).update(env=["legacy-value"])
    env = {"LANG": "日本語", "ADMIN_PASSWORD": "private-value"}
    hook = Process.objects.create(machine=machine, status="exited", env=env)
    assert migrate_process_env() == 1
    assert "Left 1 non-object Process.env" in caplog.text and "legacy-value" not in caplog.text
    legacy.refresh_from_db()
    assert legacy.env == ["legacy-value"]
    assert legacy.config_set_id is None
    assert legacy.get_process_env_value("DELETE_AFTER") is None
    hook.refresh_from_db()
    assert hook.config_set_id is not None
    assert hook.config_set.config == {"LANG": "日本語"}
    assert hook.env == env
    assert migrate_process_env() == 0


def test_process_env_admin_search_and_abx_dl_command(admin_client, snapshot, django_user_model):
    from django.urls import reverse
    from archivebox.core.models import ArchiveResult
    from archivebox.tests.conftest import ADMIN_TEST_HOST

    shared = ConfigSet.objects.create(created_from_label="env vars", config={"USER_AGENT": "SharedAgent"})
    hook = Process.objects.create(
        machine=shared.machine,
        process_type="hook",
        status="exited",
        config_set=shared,
        env={"TITLE_TIMEOUT": "31", "ADMIN_PASSWORD": "private-value"},
    )
    result = ArchiveResult.objects.create(snapshot=snapshot, process=hook, plugin="title")
    response = admin_client.get(reverse("admin:machine_process_changelist"), {"q": "SharedAgent"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    rows = list(response.context["cl"].result_list)
    assert [row.pk for row in rows] == [hook.pk]
    assert "env" in rows[0].get_deferred_fields()
    detail = admin_client.get(reverse("admin:machine_process_change", args=[hook.pk]), HTTP_HOST=ADMIN_TEST_HOST)
    assert detail.status_code == 200
    assert b"USER_AGENT=SharedAgent" in detail.content
    assert b"TITLE_TIMEOUT=31" in detail.content
    assert b"private-value" not in detail.content
    result_page = admin_client.get(reverse("admin:core_archiveresult_change", args=[result.pk]), HTTP_HOST=ADMIN_TEST_HOST)
    assert result_page.status_code == 200
    assert b"abx-dl --plugins=title" in result_page.content
    for value in (b"SharedAgent", b"TITLE_TIMEOUT", b"private-value"):
        assert value not in result_page.content

    admin_client.logout()
    for user in (
        None,
        django_user_model.objects.create_user(username="reader"),
        django_user_model.objects.create_user(username="staff", is_staff=True),
    ):
        if user:
            admin_client.force_login(user)
        response = admin_client.get(reverse("admin:machine_process_change", args=[hook.pk]), HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code in (302, 403)
        assert b"SharedAgent" not in response.content
        result_page = admin_client.get(reverse("admin:core_archiveresult_change", args=[result.pk]), HTTP_HOST=ADMIN_TEST_HOST)
        assert b"SharedAgent" not in result_page.content
        assert b"data-copy-command" not in result_page.content


def test_process_env_changes_do_not_change_other_hooks():
    shared = ConfigSet.objects.create(created_from_label="env vars", config={"USER_AGENT": "SharedAgent", "HEADERS": {"Accept": "*/*"}})
    hook = Process.objects.create(machine=shared.machine, config_set=shared, env={"TIMEOUT": "20"})
    other = Process.objects.create(machine=shared.machine, config_set=shared)
    saved = Process.objects.get(pk=hook.pk)
    saved.env.update({"TIMEOUT": "40"})
    saved.save(update_fields=["env"])
    assert Process.objects.values_list("env", flat=True).get(pk=hook.pk) == {"TIMEOUT": "40"}
    saved.env["HEADERS"]["Accept"] = "text/html"
    saved.save(update_fields=["env"])
    assert Process.objects.get(pk=hook.pk).env["HEADERS"] == {"Accept": "text/html"}
    del saved.env["HEADERS"]
    del saved.env["USER_AGENT"]
    saved.save(update_fields=["env"])
    assert Process.objects.get(pk=hook.pk).env == {"TIMEOUT": "40"}
    assert Process.objects.get(pk=other.pk).env == {"USER_AGENT": "SharedAgent", "HEADERS": {"Accept": "*/*"}}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("mode", ["--migrate-only", "--rescan"])
def test_update_migrate_only_converts_existing_process_env(initialized_archive, mode):
    from archivebox.tests.conftest import cli_env, run_archivebox_cmd
    from archivebox.tests.test_orm_helpers import use_archivebox_db

    env = cli_env(disable_extractors=True)
    with use_archivebox_db(initialized_archive):
        from archivebox.machine.models import Machine

        machine = Machine.current()
        old = {
            Process.objects.create(machine=machine, status="exited", process_type=kind, env=values).pk: values
            for kind, values in [
                ("hook", {"TITLE_ENABLED": "True", "TIMEOUT": 0}),
                ("hook", {"TITLE_ENABLED": "True", "TIMEOUT": False}),
                ("hook", {"HASHES_ENABLED": "True"}),
                ("binary", {"PATH": "/usr/bin", "ABX_RUNTIME": "archivebox"}),
            ]
        }

    run_archivebox_cmd(
        ["update", mode, "--filter-type", "domain", "archivebox.io"],
        cwd=initialized_archive,
        env=env,
        check=True,
    )
    with use_archivebox_db(initialized_archive):
        assert Process.objects.filter(pk__in=old, config_set__isnull=True).count() == len(old)
    for expected in (4, 0):
        result = run_archivebox_cmd(["update", mode], cwd=initialized_archive, env=env, check=True)
        assert isinstance(result.stdout, str)
        assert f"Migrated {expected} process environments." in result.stdout
        with use_archivebox_db(initialized_archive):
            assert Process.objects.filter(pk__in=old, config_set__isnull=False).count() == len(old)
            for pk, values in old.items():
                process = Process.objects.get(pk=pk)
                assert process.env == values
                assert process.config_set.created_from is None
                assert all(type(process.env[k]) is type(v) for k, v in values.items())


def test_configset_reads_parent_chain_in_one_query(django_assert_num_queries):
    parent = ConfigSet.objects.create(created_from_label="Machine", config={"TITLE_TIMEOUT": 9})
    for i in range(15):
        parent = ConfigSet.objects.create(parent=parent, created_from_label="Crawl", config={"TIMEOUT": i})
    with django_assert_num_queries(1):
        assert parent.get_config() == {"TITLE_TIMEOUT": 9, "TIMEOUT": 14}


@pytest.mark.parametrize("read_first", [False, True])
def test_process_env_assignment_replaces_inherited_values(read_first):
    shared = ConfigSet.objects.create(created_from_label="env vars", config={"TITLE_TIMEOUT": "30"})
    process = Process.objects.create(machine=shared.machine, config_set=shared)
    process = Process.objects.get(pk=process.pk)
    if read_first:
        assert process.env["TITLE_TIMEOUT"] == "30"
    process.env = {"USER_AGENT": "replacement"}
    process.save(update_fields=["env"])
    process.refresh_from_db()
    assert process.env == {"USER_AGENT": "replacement"}
    assert process.config_set_id is None
    assert shared.get_config() == {"TITLE_TIMEOUT": "30"}


def test_migrate_process_env_reuses_matching_values_between_pages():
    from archivebox.machine.env_util import migrate_process_env

    machine = Process.current().machine
    rows = [Process.objects.create(machine=machine, status="exited", process_type="hook", env={"TIMEOUT": value}) for value in [30, 60, 30]]
    assert migrate_process_env(batch_size=1) == 3
    assert ConfigSet.objects.count() == 2
    for row in rows:
        assert Process.objects.get(pk=row.pk).env == row.env


def test_migrate_process_env_keeps_each_hooks_paths_and_typed_overrides():
    from archivebox.machine.env_util import migrate_process_env
    from archivebox.machine.models import PROCESS_STDOUT_FILE_KEY

    machine = Process.current().machine
    # A repeated hook, then a different setting with the same keys. The last
    # row must still narrow the shared config for all the earlier copies.
    environments = [
        {
            "PATH": "/usr/bin",
            "TITLE_ENABLED": "True",
            "SNAP_DIR": f"/data/snapshots/{i}",
            PROCESS_STDOUT_FILE_KEY: f'/tmp/☃/hook "{i}".log',
            "TIMEOUT": timeout,
        }
        for i, timeout in enumerate(["30", "30", "60", "30", {"seconds": False}, {"seconds": 0}])
    ]
    hooks = [Process.objects.create(machine=machine, status="exited", process_type="hook", env=env) for env in environments]
    assert migrate_process_env() == len(hooks)
    assert ConfigSet.objects.get().config == {"PATH": "/usr/bin", "TITLE_ENABLED": "True"}
    for hook, expected in zip(hooks, environments, strict=True):
        stored = Process.objects.get(pk=hook.pk)
        assert stored.env == expected
        assert Process.objects.values_list("env", flat=True).get(pk=hook.pk) == {
            k: expected[k] for k in ("SNAP_DIR", PROCESS_STDOUT_FILE_KEY, "TIMEOUT")
        }
        if isinstance(expected["TIMEOUT"], dict):
            assert stored.env["TIMEOUT"]["seconds"] is expected["TIMEOUT"]["seconds"]


def test_migrate_process_env_updates_mixed_hooks_in_one_statement():
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from archivebox.machine.env_util import migrate_process_env

    machine = Process.current().machine
    hooks = [
        Process(
            machine=machine,
            process_type="hook",
            status="exited",
            env={
                "PATH": "/usr/local/bin:/usr/bin",
                "SNAP_DIR": f"/data/archive/{i}",
                **({"CHROME_ARGS": ["--headless"]} if i % 2 else {"TITLE_ENABLED": "True"}),
            },
        )
        for i in range(500)
    ]
    Process.objects.bulk_create(hooks)
    with CaptureQueriesContext(connection) as queries:
        # The scan also sees the running writer.
        assert migrate_process_env(batch_size=len(hooks) + 1) == len(hooks)
    writes = [q["sql"] for q in queries if q["sql"].startswith("UPDATE machine_process SET")]
    assert len(writes) == 1
    assert "FROM (VALUES" in writes[0]
    assert ConfigSet.objects.count() == 2
    assert all("PATH" in config for config in ConfigSet.objects.values_list("config", flat=True))
    expected = {hook.pk: hook.env for hook in hooks}
    migrated = Process.objects.filter(pk__in=expected)
    assert dict(migrated.values_list("pk", "env")) == {pk: {"SNAP_DIR": env["SNAP_DIR"]} for pk, env in expected.items()}
    assert {hook.pk: hook.env for hook in migrated.select_related("config_set")} == expected


def test_process_search_inherits_config_and_excludes_removed_values(admin_client):
    from django.urls import reverse
    from archivebox.tests.conftest import ADMIN_TEST_HOST

    parent = ConfigSet.objects.create(created_from_label="Machine", config={"USER_AGENT": "AncestorAgent"})
    child = ConfigSet.objects.create(created_from_label="Crawl", parent=parent, config={"TIMEOUT": "60"})
    removed = ConfigSet.from_config({"TIMEOUT": "60"}, created_from_label="env vars", parent=child)
    replaced = ConfigSet.objects.create(parent=child, created_from_label="env vars", config={"USER_AGENT": "NewAgent"})
    expected = Process.objects.create(machine=parent.machine, config_set=child, env={"TITLE_TIMEOUT": "20"})
    Process.objects.create(machine=parent.machine, config_set=child, env={"USER_AGENT": "InlineAgent"})
    for config_set in (removed, replaced):
        Process.objects.create(machine=parent.machine, config_set=config_set)
    response = admin_client.get(reverse("admin:machine_process_changelist"), {"q": "AncestorAgent"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    assert [row.pk for row in response.context["cl"].result_list] == [expected.pk]


@pytest.mark.django_db(transaction=True)
def test_configset_upgrade_checks_new_foreign_keys_without_scanning_existing_tables(initialized_archive):
    from django.db import connection
    from django.db.migrations.executor import MigrationExecutor
    from django.test.utils import CaptureQueriesContext
    from archivebox.tests.test_orm_helpers import use_archivebox_db

    with use_archivebox_db(initialized_archive):
        assert not ConfigSet.objects.exists()
        MigrationExecutor(connection).migrate([("machine", "0023_repair_binary_field_indexes")])
        assert "machine_configset" not in connection.introspection.table_names()
        with connection.cursor() as cursor:
            assert "config_set_id" not in {row[1] for row in cursor.execute("PRAGMA table_info(machine_process)")}
        with CaptureQueriesContext(connection) as queries:
            MigrationExecutor(connection).migrate([("machine", "0024_configset")])
        checks = [q["sql"] for q in queries if "PRAGMA foreign_key_check" in q["sql"]]
        assert checks == ['PRAGMA foreign_key_check("machine_configset")']
        with connection.cursor() as cursor:
            assert cursor.execute("PRAGMA foreign_keys").fetchone() == (1,)
            assert cursor.execute("PRAGMA foreign_key_check").fetchall() == []
            assert any(
                row[2:5] == ("machine_configset", "config_set_id", "id")
                for row in cursor.execute("PRAGMA foreign_key_list(machine_process)")
            )


@pytest.mark.django_db(transaction=True)
def test_configset_rollback_refuses_to_drop_saved_history(initialized_archive):
    from django.db import connection
    from django.db.migrations.exceptions import IrreversibleError
    from django.db.migrations.executor import MigrationExecutor
    from archivebox.tests.test_orm_helpers import use_archivebox_db

    with use_archivebox_db(initialized_archive):
        saved = ConfigSet.objects.create(created_from_label="Process.env", config={"TITLE_TIMEOUT": "42"})
        hook = Process.objects.create(machine=saved.machine, config_set=saved, env={"TIMEOUT": "60"})
        with pytest.raises(IrreversibleError, match="restore the pre-upgrade database backup"):
            MigrationExecutor(connection).migrate([("machine", "0023_repair_binary_field_indexes")])
        assert ("machine", "0024_configset") in MigrationExecutor(connection).loader.applied_migrations
        assert Process.objects.get(pk=hook.pk).env == {"TITLE_TIMEOUT": "42", "TIMEOUT": "60"}


@pytest.mark.django_db(transaction=True)
def test_paused_crawl_does_not_record_unused_config(crawl):
    from archivebox.workers.runner import run_crawl

    crawl.status = crawl.StatusChoices.PAUSED
    crawl.save(update_fields=["status"])
    run_crawl(str(crawl.pk), show_progress=False)
    crawl.refresh_from_db()
    assert crawl.status == crawl.StatusChoices.PAUSED
    assert not crawl.snapshot_set.exists()
    assert not ConfigSet.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_capture_deletion_prunes_only_unshared_process_history(snapshot):
    from archivebox.core.models import ArchiveResult

    writer = Process.current()
    crawl = snapshot.crawl
    base = ConfigSet.objects.create(created_from=writer.machine, created_from_label="Machine.config")
    shared = ConfigSet.objects.create(parent=base, created_from=crawl, created_from_label="Crawl.config")
    leaf = ConfigSet.objects.create(parent=shared, created_from=snapshot, created_from_label="env vars")
    first, second = (
        Process.objects.create(machine=writer.machine, process_type="hook", status="exited", config_set=leaf) for _ in range(2)
    )
    setup = Process.objects.create(machine=writer.machine, process_type="hook", status="exited", config_set=shared)
    result = ArchiveResult.objects.create(snapshot=snapshot, plugin="title", process=first)
    ArchiveResult.objects.create(snapshot=snapshot, plugin="wget", process=second)
    result.delete()
    assert not Process.objects.filter(pk=first.pk).exists()
    assert Process.objects.get(pk=second.pk).config_set == leaf
    snapshot.delete()
    assert not Process.objects.filter(pk=second.pk).exists()
    assert not ConfigSet.objects.filter(pk=leaf.pk).exists()
    assert Process.objects.get(pk=setup.pk).config_set == shared
    crawl.delete()
    assert not Process.objects.filter(pk=setup.pk).exists()
    assert not ConfigSet.objects.filter(pk__in=[base.pk, shared.pk, leaf.pk]).exists()
    assert Process.objects.filter(pk=writer.pk).exists()


@pytest.mark.django_db(transaction=True)
def test_configset_delete_uses_process_index(initialized_archive):
    from django.db import connection
    from django.db.migrations.executor import MigrationExecutor
    from django.test.utils import CaptureQueriesContext
    from archivebox.tests.test_orm_helpers import use_archivebox_db

    with use_archivebox_db(initialized_archive):
        saved = ConfigSet.objects.create(created_from_label="Process.env", config={"TIMEOUT": "42"})
        hook = Process.objects.create(machine=saved.machine, config_set=saved)

        # Explain the actual FK check. An index on ConfigSet.process only
        # finds writers and leaves SQLite scanning all consumers at deletion.
        def plan():
            with connection.cursor() as cursor:
                cursor.execute("EXPLAIN QUERY PLAN DELETE FROM machine_configset WHERE id = %s", [saved.pk.hex])
                return [row[3] for row in cursor.fetchall() if "machine_process" in row[3]]

        assert any("mach_proc_config_set_idx" in step for step in plan())
        with CaptureQueriesContext(connection) as queries:
            MigrationExecutor(connection).migrate([("machine", "0025_remove_process_url")])
            assert not any("mach_proc_config_set_idx" in step for step in plan())
            MigrationExecutor(connection).migrate([("machine", "0026_process_config_set_index")])
        assert not any("PRAGMA foreign_key_check" in q["sql"] for q in queries)
        assert any("mach_proc_config_set_idx" in step for step in plan())
        assert Process.objects.get(pk=hook.pk).env["TIMEOUT"] == "42"
