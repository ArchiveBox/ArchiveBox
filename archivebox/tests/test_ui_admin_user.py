"""User admin UI tests."""

from archivebox.tests import user_manager
import pytest
from urllib.parse import parse_qs, urlsplit
from archivebox.tests.export_helpers import export_action_urls
from django.urls import reverse

from archivebox.tests.conftest import ADMIN_TEST_HOST, set_machine_config

pytestmark = pytest.mark.django_db


class TestUserAdmin:
    def test_user_admin_list_view_renders(self, client, admin_user):
        client.force_login(admin_user)
        response = client.get(reverse("admin:auth_user_changelist"), HTTP_HOST=ADMIN_TEST_HOST)

        assert response.status_code == 200
        assert b"Select user to change" in response.content
        for format in ("csv", "jsonl"):
            path = reverse("admin:core_snapshot_export", args=[format])
            assert (f"{path}?crawl__created_by__id__exact={admin_user.pk}&sort=-created_at%2C-id", format) in export_action_urls(
                response.content,
            )
        links = {format: url for url, format in export_action_urls(response.content) if format in {"rss", "rss_public"}}
        assert "api_key" not in parse_qs(urlsplit(links["rss"]).query)
        assert parse_qs(urlsplit(links["rss_public"]).query)["public_only"] == ["1"]
        assert "api_key" not in parse_qs(urlsplit(links["rss_public"]).query)
        assert b"/api/v1/core/snapshots/export/rss?" not in response.content
        assert b"RSS" in response.content

    def test_user_admin_change_view_renders_private_and_public_exports(self, client, admin_user):
        client.force_login(admin_user)
        response = client.get(reverse("admin:auth_user_change", args=[admin_user.pk]), HTTP_HOST=ADMIN_TEST_HOST)

        assert response.status_code == 200
        for format in ("csv", "jsonl"):
            path = reverse("admin:core_snapshot_export", args=[format])
            assert (f"{path}?crawl__created_by__id__exact={admin_user.pk}&sort=-created_at%2C-id", format) in export_action_urls(
                response.content,
            )
        links = {format: url for url, format in export_action_urls(response.content) if format in {"rss", "rss_public"}}
        assert "api_key" not in parse_qs(urlsplit(links["rss"]).query)
        assert parse_qs(urlsplit(links["rss_public"]).query)["public_only"] == ["1"]
        assert "api_key" not in parse_qs(urlsplit(links["rss_public"]).query)
        assert b"/api/v1/core/snapshots/export/rss?" not in response.content


@pytest.mark.django_db(transaction=True)
def test_staff_model_permissions(admin_user, live_server, browser_runtime):
    from playwright.sync_api import expect, sync_playwright

    port = urlsplit(live_server.url).port
    origin = f"http://admin.archivebox.localhost:{port}"
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    staff = user_manager().create_user(username="researcher", is_staff=True)
    url = origin + reverse("admin:auth_user_change", args=[staff.pk])
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.goto(f"{origin}/admin/login/?next=/admin/")
        page.locator("#id_username").fill(admin_user.username)
        page.locator("#id_password").fill("testpassword")
        page.locator('input[type="submit"]').click()
        page.wait_for_url("**/admin/")
        page.goto(url)
        row = page.get_by_role("group", name="Crawl jobs", exact=True)
        all_actions = row.get_by_role("checkbox", name="All", exact=True)
        add = row.get_by_role("checkbox", name="Add", exact=True)
        expect(all_actions).not_to_be_checked()
        add.check()
        expect(all_actions).to_be_checked(indeterminate=True)
        assert row.evaluate("el => el.scrollWidth <= el.clientWidth")
        all_actions.click()
        expect(row.locator("input:checked")).to_have_count(5)
        all_actions.uncheck()
        expect(row.locator("input:checked")).to_have_count(0)
        all_actions.check()
        page.get_by_role("button", name="Save", exact=True).click()
        expect(page.locator(".messagelist .success")).to_be_visible()
        expect(all_actions).to_be_checked()
        browser.close()
    staff.refresh_from_db()
    assert not staff.is_superuser
    assert staff.get_all_permissions() == {f"crawls.{action}_crawl" for action in ("view", "add", "change", "delete")}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("bulk", [False, True])
def test_user_delete_reserves_sqlite_writer_before_webhook_lookup(tmp_path, client, hermetic_lib_dir, bulk):
    import sqlite3
    from contextlib import closing

    from django.core.management import call_command
    from django.db import connection

    from archivebox.core.models import Folder
    from archivebox.machine.models import Process
    from archivebox.workers.filesystem_background_jobs import DELETE_WORKER_TYPE
    from archivebox.tests.test_orm_helpers import use_archivebox_db

    if connection.vendor != "sqlite":
        pytest.skip("SQLite writer reservation")
    path = tmp_path / "index.sqlite3"
    connection.ensure_connection()
    with closing(sqlite3.connect(path)) as backup:
        connection.connection.backup(backup)

    with use_archivebox_db(tmp_path), closing(sqlite3.connect(path, isolation_level=None, timeout=0)) as independent:
        assert independent.execute("pragma journal_mode=wal").fetchone() == ("wal",)
        independent.execute("create table unrelated_capture_write (value integer)")
        users = user_manager()
        admin = users.create_superuser(username="deletion-admin")
        target = users.create_user(username="deletion-target")
        from archivebox.core.models import Snapshot
        from archivebox.crawls.models import Crawl

        folder = Folder.objects.create(name="retained", created_by=target)
        empty = Folder.objects.create(name="empty", created_by=target)
        crawl = Crawl.objects.create(created_by=admin, urls="https://www.djangoproject.com/")
        remaining = Snapshot.objects.create(crawl=crawl, url=crawl.urls, folder=folder)
        client.force_login(admin)
        Process.current()
        blocked = []

        def concurrent_capture(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            if not blocked and connection.in_atomic_block and sql.startswith("SELECT") and '"api_outboundwebhook"' in sql:
                try:
                    independent.execute("insert into unrelated_capture_write values(1)")
                except sqlite3.OperationalError as err:
                    blocked.append(err.sqlite_errorname)
                else:
                    blocked.append("committed")
            return result

        previous_mode = getattr(connection, "transaction_mode")
        if bulk:
            response = client.post(
                reverse("admin:auth_user_changelist"),
                {"action": "delete_selected", "_selected_action": target.pk, "post": "yes"},
                HTTP_HOST=ADMIN_TEST_HOST,
            )
        else:
            response = client.post(reverse("admin:auth_user_delete", args=[target.pk]), {"post": "yes"}, HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 302
        assert users.filter(pk=target.pk).exists()
        job = Process.objects.get(worker_type=DELETE_WORKER_TYPE)
        assert job.status == Process.StatusChoices.QUEUED

        with connection.execute_wrapper(concurrent_capture):
            call_command("delete_archive_user", target.pk, admin.pk, process_id=job.pk)
        assert blocked == ["SQLITE_BUSY"]
        assert not users.filter(pk=target.pk).exists()
        folder.refresh_from_db()
        assert folder.created_by_id is None
        assert Snapshot.objects.get(pk=remaining.pk).folder_id == folder.pk
        assert not Folder.objects.filter(pk=empty.pk).exists()
        assert getattr(connection, "transaction_mode") == previous_mode
        independent.execute("insert into unrelated_capture_write values(1)")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("bulk", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
def test_user_admin_deletes_owned_archive_data(client, admin_user, django_user_model, recursive_test_site, hermetic_lib_dir, bulk, legacy):
    from urllib.request import urlopen

    from django.contrib.auth.models import Permission
    from django.core.management import call_command
    from django.core.management.base import CommandError

    from archivebox.config import CONSTANTS
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl
    from archivebox.machine.models import Process
    from archivebox.workers.filesystem_background_jobs import DELETE_WORKER_TYPE

    target = django_user_model.objects.create_user(username="archive-delete-target")
    other = django_user_model.objects.create_user(username="archive-delete-other")
    client.force_login(admin_user)
    url = recursive_test_site["root_url"]
    with urlopen(url, timeout=5) as response:
        assert response.status == 200
        page = response.read()
    assert page

    def make_capture(owner, historical=False):
        crawl = Crawl.objects.create(created_by=owner, urls=url)
        if historical:
            _, physical_crawl_dir = crawl.output_dir_candidates
            physical_crawl_dir.mkdir(parents=True)
            assert crawl.migrate_legacy_output_dir()
            assert crawl.output_dir.resolve() == physical_crawl_dir
        else:
            physical_crawl_dir = crawl.output_dir
        snapshot = Snapshot.objects.create(crawl=crawl, url=url, fs_version=Snapshot.filesystem.current)
        output = snapshot.output_dir
        assert output.is_relative_to(CONSTANTS.USERS_DIR / owner.username)
        output.mkdir(parents=True)
        (output / "index.html").write_bytes(page)
        snapshot.ensure_crawl_symlink()
        links = [path for path in crawl.output_dir.rglob("*") if path.is_symlink()]
        assert len(links) == 1
        assert links[0].resolve() == output
        (physical_crawl_dir / "urls.txt").write_text(url + "\n", encoding="utf-8")
        return crawl, snapshot, output, links[0], physical_crawl_dir

    crawl, snapshot, output, link, physical_crawl_dir = make_capture(target, historical=legacy)
    other_crawl, other_snapshot, other_output, other_link, _ = make_capture(other)
    Process.current()
    if not bulk and not legacy:
        staff = django_user_model.objects.create_user(username="archive-delete-staff", is_staff=True)
        staff.user_permissions.add(Permission.objects.get(content_type__app_label="auth", codename="delete_user"))
        client.force_login(staff)
        queued = client.post(reverse("admin:auth_user_delete", args=[target.pk]), {"post": "yes"}, HTTP_HOST=ADMIN_TEST_HOST)
        assert queued.status_code == 302
        denied = Process.objects.get(worker_type=DELETE_WORKER_TYPE)
        with pytest.raises(CommandError, match="Missing permission"):
            call_command("delete_archive_user", target.pk, staff.pk, process_id=denied.pk)
        denied.refresh_from_db()
        assert denied.exit_code == 1
        assert django_user_model.objects.filter(pk=target.pk).exists()
        assert (output / "index.html").read_bytes() == page
        departing = django_user_model.objects.create_superuser(username="departing-admin")
        client.force_login(departing)
        client.post(reverse("admin:auth_user_delete", args=[target.pk]), {"post": "yes"}, HTTP_HOST=ADMIN_TEST_HOST)
        delayed = Process.objects.get(worker_type=DELETE_WORKER_TYPE, status=Process.StatusChoices.QUEUED)
        client.force_login(admin_user)
        client.post(reverse("admin:auth_user_delete", args=[departing.pk]), {"post": "yes"}, HTTP_HOST=ADMIN_TEST_HOST)
        retiring = Process.objects.filter(worker_type=DELETE_WORKER_TYPE, status=Process.StatusChoices.QUEUED).exclude(pk=delayed.pk).get()
        call_command("delete_archive_user", departing.pk, admin_user.pk, process_id=retiring.pk)
        assert not django_user_model.objects.filter(pk=departing.pk).exists()
        with pytest.raises(CommandError, match="no longer an active administrator"):
            call_command("delete_archive_user", target.pk, departing.pk, process_id=delayed.pk)
        assert not django_user_model.objects.filter(pk=departing.pk).exists()
        assert django_user_model.objects.filter(pk=target.pk).exists()
        assert (output / "index.html").read_bytes() == page

    if bulk:
        response = client.post(
            reverse("admin:auth_user_changelist"),
            {"action": "delete_selected", "_selected_action": target.pk, "post": "yes"},
            HTTP_HOST=ADMIN_TEST_HOST,
        )
    else:
        response = client.post(reverse("admin:auth_user_delete", args=[target.pk]), {"post": "yes"}, HTTP_HOST=ADMIN_TEST_HOST)

    assert response.status_code == 302
    assert django_user_model.objects.filter(pk=target.pk).exists()
    assert (output / "index.html").read_bytes() == page
    assert physical_crawl_dir.exists()
    assert link.resolve() == output
    job = Process.objects.get(worker_type=DELETE_WORKER_TYPE, status=Process.StatusChoices.QUEUED)
    delayed_target = None
    if not bulk and not legacy:
        duplicate = client.post(reverse("admin:auth_user_delete", args=[target.pk]), {"post": "yes"}, HTTP_HOST=ADMIN_TEST_HOST)
        assert duplicate.status_code == 302
        delayed_target = (
            Process.objects.filter(worker_type=DELETE_WORKER_TYPE, status=Process.StatusChoices.QUEUED).exclude(pk=job.pk).get()
        )
    from django.db import connection

    wrote_after_removal = []

    def inspect_final_write(execute, sql, params, many, context):
        if connection.in_atomic_block and sql.startswith("INSERT INTO") and '"django_admin_log"' in sql:
            # The last cascade must never collect snapshots or perform storage work.
            wrote_after_removal.append(
                (
                    list(output.iterdir()) == [output / "DELETED_AT.txt"] and not physical_crawl_dir.exists(),
                    Snapshot.objects.filter(pk=snapshot.pk).exists(),
                    Crawl.objects.filter(pk=crawl.pk).exists(),
                ),
            )
        return execute(sql, params, many, context)

    call_command("delete_archive_user", target.pk, admin_user.pk, process_id=job.pk)
    target.refresh_from_db()
    job.refresh_from_db()
    assert not target.is_active and job.status == Process.StatusChoices.QUEUED
    snapshot.refresh_from_db()
    assert snapshot.status == Snapshot.DELETING_STATE
    crawl.refresh_from_db(fields=["status"])
    assert crawl.status == Crawl.StatusChoices.PAUSED
    assert (output / "index.html").read_bytes() == page
    marker = CONSTANTS.USERS_DIR / target.username / "DELETED_AT.txt"
    text = marker.read_text()
    assert text.splitlines()[0] == job.created_at.isoformat()
    assert snapshot.config["_DELETED_AT"] == text

    from archivebox.workers.filesystem_background_jobs import job_queue

    def account_progress():
        return next(row for row in job_queue.rows() if row["label"] == "Deleting user accounts")

    # The account job yields to the snapshot runner. It has already begun
    # work even though its Process is queued again for finalization.
    if delayed_target is None:
        progress = account_progress()
        assert not progress["queued"]
        assert (progress["done"], progress["total"], progress["unit"]) == (0, 3, "records")
    Snapshot.delete_requested(drain=True)
    if delayed_target is None:
        progress = account_progress()
        assert (progress["done"], progress["total"], progress["unit"]) == (1, 3, "records")
        assert progress["detail"] == target.username
    assert (output / "DELETED_AT.txt").read_text() == text
    assert django_user_model.objects.filter(pk=target.pk, is_active=False).exists()
    with connection.execute_wrapper(inspect_final_write):
        call_command("delete_archive_user", target.pk, admin_user.pk, process_id=job.pk)
    assert wrote_after_removal == [(True, False, False)]
    assert marker.read_text() == text
    if not bulk and not legacy:
        with pytest.raises(CommandError, match="selected user no longer exists"):
            assert delayed_target is not None
            call_command("delete_archive_user", target.pk, admin_user.pk, process_id=delayed_target.pk)
    job.refresh_from_db()
    assert job.status == Process.StatusChoices.EXITED and job.exit_code == 0
    assert not django_user_model.objects.filter(pk=target.pk).exists()
    # A retained DELETED_AT.txt on any node would delete a replacement
    # account on the next scan, even with a different local primary key.
    with pytest.raises(CommandError, match="DELETED_AT.txt"):
        call_command("createsuperuser", username=target.username, email=admin_user.email, interactive=False)
    response = client.post(reverse("admin:auth_user_add"), {"username": target.username}, HTTP_HOST=ADMIN_TEST_HOST, follow=True)
    assert b"DELETED_AT.txt" in response.content
    response = client.post(
        reverse("admin:auth_user_change", args=[other.pk]),
        {"username": target.username},
        HTTP_HOST=ADMIN_TEST_HOST,
        follow=True,
    )
    assert b"DELETED_AT.txt" in response.content
    assert not django_user_model.objects.filter(username=target.username).exists()
    assert marker.read_text() == text
    assert not Crawl.objects.filter(pk=crawl.pk).exists()
    assert not Snapshot.objects.filter(pk=snapshot.pk).exists()
    assert list(output.iterdir()) == [output / "DELETED_AT.txt"]
    assert not crawl.output_dir.exists()
    assert not crawl.output_dir.is_symlink()
    assert not physical_crawl_dir.exists()
    assert not link.is_symlink()
    assert Crawl.objects.filter(pk=other_crawl.pk).exists()
    assert Snapshot.objects.filter(pk=other_snapshot.pk).exists()
    assert other_link.resolve() == other_output
    assert (other_output / "index.html").read_bytes() == page


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("with_snapshot", [False, True])
def test_worker_can_delete_the_account_that_queued_its_own_deletion(
    client,
    admin_user,
    hermetic_lib_dir,
    with_snapshot,
    recursive_test_site,
):
    from django.contrib.auth import get_user_model
    from django.core.management import call_command

    from archivebox.machine.models import Process
    from archivebox.workers.filesystem_background_jobs import DELETE_WORKER_TYPE

    Process.current()
    client.force_login(admin_user)
    from archivebox.core.models import Snapshot

    if with_snapshot:
        from archivebox.crawls.models import Crawl

        crawl = Crawl.objects.create(created_by=admin_user, urls=recursive_test_site["root_url"])
        Snapshot.objects.create(crawl=crawl, url=crawl.urls, fs_version=Snapshot.filesystem.current)
    url = reverse("admin:auth_user_delete", args=[admin_user.pk])
    confirmation = client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
    assert confirmation.status_code == 200
    assert b"The worker will check deletion permissions" in confirmation.content
    queued = client.post(url, {"post": "yes"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert queued.status_code == 302
    assert get_user_model().objects.filter(pk=admin_user.pk).exists()
    job = Process.objects.get(worker_type=DELETE_WORKER_TYPE, status=Process.StatusChoices.QUEUED)
    call_command("delete_archive_user", admin_user.pk, admin_user.pk, process_id=job.pk)
    if with_snapshot:
        assert get_user_model().objects.filter(pk=admin_user.pk, is_active=False).exists()
        Snapshot.delete_requested(drain=True)
        call_command("delete_archive_user", admin_user.pk, admin_user.pk, process_id=job.pk)
    assert not get_user_model().objects.filter(pk=admin_user.pk).exists()
    job.refresh_from_db()
    assert job.status == Process.StatusChoices.EXITED and job.exit_code == 0


@pytest.mark.parametrize("ordering", ["", "3", "-3"])
def test_user_badges_do_not_join_snapshots_for_pagination(admin_client, admin_user, django_user_model, ordering):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl

    other = django_user_model.objects.create_user(username="reader")
    crawl = Crawl.objects.create(urls="https://www.djangoproject.com/", created_by=admin_user)
    Snapshot.objects.create(url=crawl.urls, crawl=crawl)
    with CaptureQueriesContext(connection) as queries:
        response = admin_client.get(reverse("admin:auth_user_changelist"), {"o": ordering}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    totals = {row.pk: row.snapshot_count for row in response.context["cl"].result_list}
    assert totals[admin_user.pk] == 1 and totals[other.pk] == 0
    if ordering:
        assert list(totals.values()) == sorted(totals.values(), reverse=ordering.startswith("-"))
    assert not any("COUNT(DISTINCT" in q["sql"] and "core_snapshot" in q["sql"] for q in queries)
    assert not any(q["sql"].startswith("SELECT COUNT(") and "core_snapshot" in q["sql"] for q in queries)


@pytest.mark.django_db(transaction=True)
def test_delete_user_respects_transfers_and_shared_records(admin_client, admin_user, django_user_model, recursive_test_site):
    from django.core.management import call_command
    from archivebox.config import CONSTANTS
    from archivebox.core.models import ArchiveResult, Folder, Snapshot, Tag
    from archivebox.crawls.models import Crawl
    from archivebox.importers.models import ImporterRun, ImporterSource
    from archivebox.machine.models import Process
    from archivebox.personas.models import Persona
    from archivebox.storage.models import File
    from archivebox.workers.filesystem_background_jobs import DELETE_WORKER_TYPE

    machine = Process.current().machine
    user = django_user_model.objects.create_user(username="archive-delete-target")
    url = recursive_test_site["root_url"]
    persona = Persona.objects.create(created_by=user, name="Import")
    source = ImporterSource.objects.create(created_by=user, persona=persona, name="Bookmarks")
    run = ImporterRun.objects.create(source=source)
    other = ImporterSource.objects.create(created_by=admin_user, persona=persona, name="Reading list")
    crawl = Crawl.objects.create(created_by=user, urls=url, persona=persona, status="sealed", retry_at=None)
    retained = Crawl.objects.create(created_by=admin_user, urls=url, status="sealed", retry_at=None)
    parent = Folder.objects.create(created_by=user, name="Reading")
    folder = Folder.objects.create(created_by=admin_user, owner=user, parent=parent, name="Saved")
    empty = Folder.objects.create(created_by=user, name="Empty")
    transferred = Folder.objects.create(created_by=user, owner=admin_user, name="Transferred", parent=empty)
    incoming = Snapshot.objects.create(crawl=retained, owner=user, url=url, folder=empty)
    removed = Snapshot.objects.create(crawl=crawl, url=url, folder=empty)
    saved = Snapshot.objects.create(
        crawl=crawl,
        owner=admin_user,
        url=url + "index.html",
        folder=folder,
        status="sealed",
        retry_at=None,
        fs_version=Snapshot.filesystem.current,
    )
    tag = Tag.objects.create(name="reading", created_by=user)
    unused = Tag.objects.create(name="discard", created_by=user)
    removed.tags.add(tag, unused)
    saved.tags.add(tag)
    before = saved.output_dir
    title = before / "title/title.txt"
    title.parent.mkdir(parents=True)
    title.write_text(saved.url)
    hook = Process.objects.create(machine=machine, process_type="hook", status="exited", pwd=str(title.parent))
    result = ArchiveResult.objects.create(snapshot=saved, process=hook, plugin="title", status="succeeded")
    entry = File.objects.create(snapshot=saved, archiveresult=result, path=title.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix())
    saved.write_index_jsonl()
    saved.ensure_crawl_symlink()

    response = admin_client.post(reverse("admin:auth_user_delete", args=[user.pk]), {"post": "yes"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 302
    job = Process.objects.get(worker_type=DELETE_WORKER_TYPE)
    from archivebox.cli.archivebox_crawl import transfer_owner_cmd
    from archivebox.workers.filesystem_background_jobs import TRANSFER_WORKER_TYPE

    for _ in range(4):
        call_command("delete_archive_user", user.pk, admin_user.pk, process_id=job.pk)
        for move in Process.objects.filter(worker_type=TRANSFER_WORKER_TYPE, status="queued"):
            transfer_owner_cmd.main(args=[*move.cmd[2:], "--process-id", str(move.pk)], standalone_mode=False)
            move.refresh_from_db()
            assert move.exit_code == 0
        job.refresh_from_db()
        if job.exit_code is not None:
            break
        Snapshot.delete_requested(drain=True)
    assert job.exit_code == 0
    assert not django_user_model.objects.filter(pk=user.pk).exists()
    assert not ImporterSource.objects.filter(pk=source.pk).exists()
    assert not ImporterRun.objects.filter(pk=run.pk).exists()
    assert not Persona.objects.filter(pk=persona.pk).exists()
    other.refresh_from_db()
    assert not other.enabled and other.persona_id is None
    assert not Snapshot.objects.filter(pk__in=[incoming.pk, removed.pk]).exists()
    assert not Crawl.objects.filter(pk=crawl.pk).exists()
    assert Crawl.objects.filter(pk=retained.pk).exists()
    saved.refresh_from_db()
    assert saved.created_by == admin_user and saved.folder_id == folder.pk
    assert saved.tags.get() == tag
    assert not Tag.objects.filter(pk=unused.pk).exists()
    assert not Folder.objects.filter(pk=empty.pk).exists()
    assert Folder.objects.filter(pk__in=[parent.pk, folder.pk, transferred.pk]).count() == 3
    transferred.refresh_from_db()
    assert transferred.owner == admin_user and transferred.parent_id is None
    assert saved.output_dir.is_relative_to(CONSTANTS.USERS_DIR / admin_user.username)
    assert (saved.output_dir / "title/title.txt").read_text() == saved.url
    assert str(saved.crawl_id) in (saved.output_dir / "index.jsonl").read_text()
    assert not title.exists()
    hook.refresh_from_db()
    entry.refresh_from_db()
    assert hook.pwd == str(saved.output_dir / "title")
    assert entry.path.name == (saved.output_dir / "title/title.txt").relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
