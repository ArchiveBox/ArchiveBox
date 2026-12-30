import pytest

from archivebox.tests.conftest import API_TEST_HOST, api_client_request


pytestmark = pytest.mark.django_db(transaction=True)


def test_basic_success_case_request(client, tmp_path, api_admin_user):
    response = api_client_request(
        client,
        "post",
        "/api/v1/auth/get_api_token",
        payload={
            "username": api_admin_user.username,
            "password": "testpass123",
        },
        headers={"HTTP_HOST": API_TEST_HOST},
    )

    assert response.status_code == 200, response.content
    assert response.json()["success"] is True


@pytest.mark.parametrize("remaining_seconds", [None, 30 * 86400, 1, -1])
def test_login_key_lifetime_and_existing_keys(client, api_admin_user, remaining_seconds):
    from datetime import datetime, timedelta, timezone as datetime_timezone
    from unittest.mock import patch

    from archivebox.api.models import APIToken

    now = datetime(2026, 11, 18, 12, 0, tzinfo=datetime_timezone.utc)
    existing = None
    before = None
    if remaining_seconds is not None:
        existing = APIToken.objects.create(
            created_by=api_admin_user,
            created_at=now - timedelta(days=30),
            expires=now + timedelta(seconds=remaining_seconds),
        )
        before = APIToken.objects.filter(pk=existing.pk).values().get()

    # Freeze only the clock: authentication, request handling and DB writes are real.
    with patch("django.utils.timezone.now", return_value=now):
        response = api_client_request(
            client,
            "post",
            "/api/v1/auth/get_api_token",
            payload={"username": api_admin_user.username, "password": "testpass123"},
            headers={"HTTP_HOST": API_TEST_HOST},
        )

    assert response.status_code == 200, response.content
    payload = response.json()
    assert payload["success"] is True
    issued = APIToken.objects.get(token=payload["token"])
    if remaining_seconds is not None and remaining_seconds > 0:
        assert existing is not None
        assert issued.pk == existing.pk
        assert issued.expires == now + timedelta(seconds=remaining_seconds)
        assert APIToken.objects.filter(created_by=api_admin_user).count() == 1
    else:
        assert issued.expires == now + timedelta(days=120)
        assert APIToken.objects.filter(created_by=api_admin_user).count() == (2 if existing else 1)
        if existing is not None:
            assert issued.pk != existing.pk
    assert issued.expires is not None
    assert payload["expires"] == issued.expires.isoformat()
    if existing is not None:
        assert APIToken.objects.filter(pk=existing.pk).values().get() == before


@pytest.mark.parametrize(("staff", "superuser"), [(False, False), (True, False), (True, True)])
def test_login_issues_the_same_key_only_on_its_own_origin(admin_user, api_admin_user, staff, superuser):
    from django.conf import settings
    from django.test import Client

    from archivebox.tests.conftest import ADMIN_TEST_HOST

    # Keep a separate administrator so login does not start first-run setup.
    api_admin_user.is_staff = staff
    api_admin_user.is_superuser = superuser
    api_admin_user.save()
    client = Client(enforce_csrf_checks=True)
    origin = f"http://{ADMIN_TEST_HOST}"
    client.get("/admin/login/", HTTP_HOST=ADMIN_TEST_HOST)
    login = client.post(
        "/admin/login/",
        {"username": api_admin_user.username, "password": "testpass123"},
        HTTP_HOST=ADMIN_TEST_HOST,
        HTTP_ORIGIN=origin,
        HTTP_X_CSRFTOKEN=client.cookies[settings.CSRF_COOKIE_NAME].value,
    )
    assert login.status_code == 302
    path = "/api/v1/auth/get_api_token"
    headers = {
        "Host": ADMIN_TEST_HOST,
        "Origin": origin,
        "X-CSRFToken": client.cookies[settings.CSRF_COOKIE_NAME].value,
    }
    password = client.post(
        path,
        {"username": api_admin_user.username, "password": "testpass123"},
        content_type="application/json",
        headers=headers,
    )
    assert password.json()["success"] is True
    signed_in = client.post(path, {}, content_type="application/json", headers=headers)
    assert signed_in.json()["success"] is True
    assert signed_in.json()["token"] == password.json()["token"]
    assert signed_in["Cache-Control"] == "no-store"
    # Failed or incomplete password attempts must never fall back to a session.
    for payload in ({"username": api_admin_user.username}, {"username": api_admin_user.username, "password": "incorrect"}):
        assert client.post(path, payload, content_type="application/json", headers=headers).json()["success"] is False
    for invalid in ({"Origin": ""}, {"Origin": f"http://{API_TEST_HOST}"}, {"X-CSRFToken": ""}):
        assert client.post(path, {}, content_type="application/json", headers=headers | invalid).status_code == 403
    client.logout()
    assert client.post(path, {}, content_type="application/json", headers=headers).json()["success"] is False
