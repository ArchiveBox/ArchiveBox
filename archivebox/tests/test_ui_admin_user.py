"""User admin UI tests."""

import pytest
from urllib.parse import parse_qs, urlsplit
from archivebox.tests.export_helpers import export_action_urls
from django.urls import reverse

from archivebox.tests.conftest import ADMIN_TEST_HOST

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
@pytest.mark.parametrize("bulk", [False, True])
def test_user_delete_reserves_sqlite_writer_before_webhook_lookup(tmp_path, client, bulk):
    import sqlite3
    from contextlib import closing

    from django.contrib.auth import get_user_model
    from django.db import connection

    from archivebox.core.models import Folder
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
        users = get_user_model().objects
        admin = users.create_superuser(username="deletion-admin")
        target = users.create_user(username="deletion-target")
        folder = Folder.objects.create(name="retained", created_by=target)
        client.force_login(admin)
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

        previous_mode = connection.transaction_mode
        with connection.execute_wrapper(concurrent_capture):
            if bulk:
                response = client.post(
                    reverse("admin:auth_user_changelist"),
                    {"action": "delete_selected", "_selected_action": target.pk, "post": "yes"},
                    HTTP_HOST=ADMIN_TEST_HOST,
                )
            else:
                response = client.post(reverse("admin:auth_user_delete", args=[target.pk]), {"post": "yes"}, HTTP_HOST=ADMIN_TEST_HOST)

        assert response.status_code == 302
        assert blocked == ["SQLITE_BUSY"]
        assert not users.filter(pk=target.pk).exists()
        folder.refresh_from_db()
        assert folder.created_by_id is None
        assert connection.transaction_mode == previous_mode
        independent.execute("insert into unrelated_capture_write values(1)")
