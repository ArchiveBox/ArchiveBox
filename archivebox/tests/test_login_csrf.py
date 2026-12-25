import pytest
from django.conf import settings
from django.test import Client

from archivebox.tests.conftest import ADMIN_TEST_HOST

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("failure", ["missing_cookie", "missing_token", "stale_token"])
def test_login_csrf_failure_refreshes_form(failure, admin_user):
    client = Client(enforce_csrf_checks=True, HTTP_HOST=ADMIN_TEST_HOST)
    path = "/admin/login/?next=/admin/auth/user/"
    assert client.get(path).status_code == 200
    token = client.cookies[settings.CSRF_COOKIE_NAME].value
    if failure == "missing_cookie":
        client.cookies.clear()
    elif failure == "stale_token":
        client.cookies.clear()
        assert client.get(path).status_code == 200
    data = {"username": admin_user.username, "password": "testpassword"}
    if failure != "missing_token":
        data["csrfmiddlewaretoken"] = token
    response = client.post(path, data)
    assert response.status_code == 302
    assert response["Location"] == path
    assert "no-store" in response["Cache-Control"]
    assert "_auth_user_id" not in client.session
    response = client.get(response["Location"])
    assert response.status_code == 200
    assert b'id="login-form"' in response.content
    data["csrfmiddlewaretoken"] = client.cookies[settings.CSRF_COOKIE_NAME].value
    response = client.post(path, data)
    assert response.status_code == 302
    assert response["Location"] == "/admin/auth/user/"
    assert client.session["_auth_user_id"] == str(admin_user.pk)


def test_csrf_failure_keeps_other_posts_and_cross_origin_login_forbidden(admin_user):
    client = Client(enforce_csrf_checks=True, HTTP_HOST=ADMIN_TEST_HOST)
    assert client.post("/admin/auth/user/add/", {"username": "rejected"}).status_code == 403
    response = client.post("/admin/login/", {"username": admin_user.username}, HTTP_ORIGIN="https://attacker.invalid")
    assert response.status_code == 403
    assert "_auth_user_id" not in client.session


def test_first_admin_csrf_failure_refreshes_setup_without_creating_user():
    from django.contrib.auth import get_user_model

    client = Client(enforce_csrf_checks=True, HTTP_HOST=ADMIN_TEST_HOST)
    response = client.post("/admin/login/", {"username": "bootstrap", "next": "https://attacker.invalid/"})
    assert response.status_code == 302 and response["Location"] == "/admin/login/"
    response = client.get(response["Location"])
    assert response.status_code == 200 and b'id="first-admin-form"' in response.content
    assert settings.CSRF_COOKIE_NAME in client.cookies
    assert not get_user_model().objects.filter(username="bootstrap").exists()
