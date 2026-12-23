"""Exercise real CLI migrations and HTTP views in isolated configured processes."""

import pytest

from archivebox.tests.conftest import run_archivebox_cmd


@pytest.mark.parametrize(
    "mode,enabled,password_signup,smtp",
    [("open", True, True, ""), ("approval", True, True, ""), ("open", True, False, ""), ("open", False, False, "127.0.0.1")],
)
def test_allauth_registration_and_login(initialized_archive, mode, enabled, password_signup, smtp):
    env = {
        "ALLAUTH_ENABLED": "true",
        "REGISTRATION_ENABLED": str(enabled),
        "ACCOUNT_SIGNUP_ENABLED": str(password_signup),
        "REGISTRATION_MODE": mode,
        "EMAIL_HOST": smtp,
        "SERVER_SECURITY_MODE": "safe-onedomain-nojsreplay",
        "BASE_URL": "http://testserver",
    }
    migrated = run_archivebox_cmd(["manage", "migrate", "--noinput"], cwd=initialized_archive, env=env, default_cli_env=True)
    assert migrated.returncode == 0, migrated.stderr
    script = """
from django.test import Client
from django.contrib.auth import get_user_model
from django.conf import settings
from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialAccount
from archivebox.core.admin_site import archivebox_admin
from lxml.html import fromstring
assert EmailAddress in archivebox_admin._registry
assert SocialAccount in archivebox_admin._registry
User = get_user_model()
c = Client(enforce_csrf_checks=True)
r = c.get('/admin/login/')
assert r.status_code == 200 and b'first-admin-form' in r.content
r = c.get('/accounts/login/')
assert r.status_code == 200, r.content
assert b'<title>Log in | ArchiveBox</title>' in r.content
assert r.headers.get('X-Frame-Options') == 'DENY'
assert r.headers.get('Content-Security-Policy') == "frame-ancestors 'none'"
assert b'Forgot your password?' in r.content
reset = fromstring(r.content).xpath('//a[contains(text(), "Forgot your password?")]')[0]
if settings.CONFIG.EMAIL_HOST:
    assert reset.get('href') == '/accounts/password/reset/' and reset.get('onclick') is None
else:
    assert reset.get('href') == '#password-reset-help'
    assert 'alert(this.dataset.message)' in reset.get('onclick')
    assert 'configure SMTP (EMAIL_HOST)' in reset.get('data-message')
    assert 'archivebox manage changepassword YOUR_USERNAME' in reset.get('data-message')
    assert 'docker compose exec archivebox archivebox manage changepassword YOUR_USERNAME' in reset.get('data-message')
assert (b'Create an account' in r.content) == settings.ACCOUNT_SIGNUP_ENABLED
# A stale login form must return to a fresh GET without authenticating the POST.
r = c.post('/accounts/login/', {'login': 'legacy', 'next': '/admin/'})
assert r.status_code == 302 and r.url == '/accounts/login/?next=/admin/', (r.status_code, r.content)
assert '_auth_user_id' not in c.session
r = c.get(r.url)
assert r.status_code == 200 and b'name="login"' in r.content
csrf = c.cookies[settings.CSRF_COOKIE_NAME].value
r = c.post('/accounts/signup/', {'email': 'new@example.com', 'username': 'newuser', 'password1': 'Sufficient-Test-Pass123!', 'password2': 'Sufficient-Test-Pass123!', 'csrfmiddlewaretoken': csrf})
user = User.objects.filter(username='newuser').first()
if settings.ACCOUNT_SIGNUP_ENABLED:
    assert user and not user.is_staff and not user.is_superuser and not user.get_all_permissions(), r.content
    assert user.is_active == (settings.CONFIG.REGISTRATION_MODE == 'open')
    assert ('_auth_user_id' in c.session) == user.is_active
    if not user.is_active:
        assert not c.login(username='newuser', password='Sufficient-Test-Pass123!')
        user.is_active = True
        user.save(update_fields=['is_active'])
        assert c.login(username='newuser', password='Sufficient-Test-Pass123!')
    assert c.get('/public/').status_code == 200
else:
    assert r.status_code == 200 and b'Sign Up Closed' in r.content, (r.status_code, r.content)
    assert user is None
# Existing username/password users retain access even with no EmailAddress migration.
legacy = User.objects.create_superuser('legacy', 'legacy@example.com', 'Sufficient-Test-Pass123!')
c = Client(enforce_csrf_checks=True)
r = c.get('/accounts/login/')
csrf = c.cookies[settings.CSRF_COOKIE_NAME].value
r = c.post('/accounts/login/', {'login': 'legacy', 'password': 'Sufficient-Test-Pass123!', 'csrfmiddlewaretoken': csrf, 'next': 'https://evil.invalid/'})
assert r.status_code == 302 and 'evil.invalid' not in r.url, (r.status_code, r.content)
assert c.session['_auth_user_id'] == str(legacy.pk)
r = c.get('/accounts/3rdparty/')
assert r.status_code == 200 and b'/accounts/password/change/' in r.content and b'/accounts/email/' in r.content
for path in ('/admin/account/emailaddress/', '/admin/socialaccount/socialaccount/'):
    r = c.get(path)
    assert r.status_code == 200, (path, r.content)
r = c.get('/accounts/logout/')
assert r.status_code == 200 and c.session['_auth_user_id'] == str(legacy.pk)
assert ' '.join(fromstring(r.content).findtext('.//title').split()) == 'Sign Out | ArchiveBox'
assert c.post('/accounts/logout/').status_code == 403
r = c.post('/accounts/logout/', {'csrfmiddlewaretoken': c.cookies[settings.CSRF_COOKIE_NAME].value})
assert r.status_code == 302 and '_auth_user_id' not in c.session
r = c.get('/admin/login/')
assert r.status_code == 302 and r.url.startswith('/accounts/login/'), (r.status_code, r.content)
r = c.get(r.url)
assert r.status_code == 200 and b'name="login"' in r.content
print('AUTH_FLOW_OK')
"""
    result = run_archivebox_cmd(["manage", "shell", "-c", script], cwd=initialized_archive, env=env, default_cli_env=True)
    assert result.returncode == 0, result.stderr or result.stdout
    assert isinstance(result.stdout, str) and "AUTH_FLOW_OK" in result.stdout


def test_installed_allauth_stays_disabled(initialized_archive):
    script = """
from django.conf import settings
from django.test import Client
from django.urls import resolve
assert not settings.ALLAUTH_ENABLED
assert 'allauth' not in settings.INSTALLED_APPS
r = Client().get('/accounts/login/?next=/add/')
assert r.status_code == 302 and r.url == '/admin/login/?next=/add/'
print('DISABLED_OK')
"""
    result = run_archivebox_cmd(
        ["manage", "shell", "-c", script],
        cwd=initialized_archive,
        env={"ALLAUTH_ENABLED": "false", "SERVER_SECURITY_MODE": "safe-onedomain-nojsreplay", "BASE_URL": "http://testserver"},
        default_cli_env=True,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    assert isinstance(result.stdout, str) and "DISABLED_OK" in result.stdout


def test_admin_login_uses_allauth_policy(initialized_archive):
    env = {
        "ALLAUTH_ENABLED": "true",
        "EMAIL_VERIFICATION": "mandatory",
        "SERVER_SECURITY_MODE": "safe-onedomain-nojsreplay",
        "BASE_URL": "http://testserver",
    }
    migrated = run_archivebox_cmd(["manage", "migrate", "--noinput"], cwd=initialized_archive, env=env, default_cli_env=True)
    assert migrated.returncode == 0, migrated.stderr
    script = """
from urllib.parse import parse_qs, urlsplit
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client
from allauth.account.models import EmailAddress
assert 'django.contrib.auth.backends.ModelBackend' not in settings.AUTHENTICATION_BACKENDS
# The first-admin setup must establish a session using the enabled backend.
bootstrap = Client(enforce_csrf_checks=True)
response = bootstrap.get('/admin/login/')
assert response.status_code == 200 and b'first-admin-form' in response.content
response = bootstrap.post('/admin/login/', {
    'username': 'bootstrap', 'password1': 'Sufficient-Test-Pass123!', 'password2': 'Sufficient-Test-Pass123!',
    'csrfmiddlewaretoken': bootstrap.cookies[settings.CSRF_COOKIE_NAME].value,
})
assert response.status_code == 302 and response.url == '/admin/'
assert bootstrap.session['_auth_user_backend'] == 'allauth.account.auth_backends.AuthenticationBackend'
assert bootstrap.get('/admin/').status_code == 200
user = get_user_model().objects.create_superuser('unverified', 'unverified@example.com', 'Sufficient-Test-Pass123!')
client = Client(enforce_csrf_checks=True)
response = client.get('/admin/login/?next=/admin/auth/user/')
assert response.status_code == 302, (response.status_code, response.content)
assert urlsplit(response.url).path == '/accounts/login/'
assert parse_qs(urlsplit(response.url).query)['next'] == ['/admin/auth/user/']
response = client.get(response.url)
assert response.status_code == 200
csrf = client.cookies[settings.CSRF_COOKIE_NAME].value
# Posting to the old password endpoint must not bypass allauth's verification gate.
response = client.post('/admin/login/', {'username': user.username, 'password': 'Sufficient-Test-Pass123!', 'csrfmiddlewaretoken': csrf})
assert response.status_code == 302 and urlsplit(response.url).path == '/accounts/login/'
assert '_auth_user_id' not in client.session
response = client.post('/accounts/login/', {'login': user.username, 'password': 'Sufficient-Test-Pass123!', 'csrfmiddlewaretoken': csrf})
assert response.status_code == 302 and response.url == '/accounts/confirm-email/', (response.status_code, response.content)
assert '_auth_user_id' not in client.session
email = EmailAddress.objects.get(user=user, email=user.email)
assert not email.verified
email.verified = True
email.save(update_fields=['verified'])
response = client.post('/accounts/login/', {'login': user.username, 'password': 'Sufficient-Test-Pass123!', 'csrfmiddlewaretoken': csrf, 'next': '/admin/auth/user/'})
assert response.status_code == 302 and response.url == '/admin/auth/user/'
assert client.session['_auth_user_id'] == str(user.pk)
assert client.get('/admin/').status_code == 200
# Authenticated nonstaff accounts must receive a denial, not a login loop.
user.is_staff = user.is_superuser = False
user.save(update_fields=['is_staff', 'is_superuser'])
assert client.get('/admin/login/').status_code == 403
print('ADMIN_ALLAUTH_POLICY_OK')
"""
    result = run_archivebox_cmd(["manage", "shell", "-c", script], cwd=initialized_archive, env=env, default_cli_env=True)
    assert result.returncode == 0, result.stderr or result.stdout
    assert isinstance(result.stdout, str) and "ADMIN_ALLAUTH_POLICY_OK" in result.stdout


def test_noadmin_mode_blocks_sso_and_password_login(initialized_archive):
    script = """
from django.conf import settings
from django.test import Client
assert settings.ALLAUTH_ENABLED
client = Client()
for path in ('/admin/login/', '/accounts/login/', '/accounts/signup/', '/accounts/oidc/company/login/', '/accounts/saml/company/acs/', '/accounts/saml/company/metadata/'):
    for method in ('get', 'post'):
        response = getattr(client, method)(path)
        assert response.status_code == 403, (path, method, response.status_code)
        assert not response.cookies
print('NOADMIN_OK')
"""
    result = run_archivebox_cmd(
        ["manage", "shell", "-c", script],
        cwd=initialized_archive,
        env={"ALLAUTH_ENABLED": "true", "SERVER_SECURITY_MODE": "unsafe-onedomain-noadmin", "BASE_URL": "http://testserver"},
        default_cli_env=True,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    assert isinstance(result.stdout, str) and "NOADMIN_OK" in result.stdout


def test_allauth_https_cookie_and_origin_boundaries(initialized_archive):
    env = {
        "ALLAUTH_ENABLED": "true",
        "SERVER_SECURITY_MODE": "safe-subdomains-fullreplay",
        "BASE_URL": "https://archivebox.example",
    }
    result = run_archivebox_cmd(["manage", "migrate", "--noinput"], cwd=initialized_archive, env=env, default_cli_env=True)
    assert result.returncode == 0, result.stderr
    script = """
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client
get_user_model().objects.create_superuser('legacy', 'legacy@example.com', 'Sufficient-Test-Pass123!')
client = Client(enforce_csrf_checks=True)
admin = {'HTTP_HOST': 'admin.archivebox.example', 'secure': True}
response = client.get('/accounts/login/', **admin)
csrf = client.cookies[settings.CSRF_COOKIE_NAME]
assert csrf['secure'] and not csrf['domain']
response = client.post('/accounts/login/', {'login': 'legacy', 'password': 'Sufficient-Test-Pass123!', 'csrfmiddlewaretoken': csrf.value}, HTTP_ORIGIN='https://admin.archivebox.example', **admin)
assert response.status_code == 302, response.content
session = response.cookies[settings.SESSION_COOKIE_NAME]
assert session['secure'] and session['httponly'] and not session['domain']
hint = response.cookies['archivebox_admin_logged_in']
assert hint.value == '1' and hint['domain'] == 'archivebox.example'
# An archived origin cannot submit login/logout, even with a valid CSRF token.
response = client.post('/accounts/logout/', {'csrfmiddlewaretoken': client.cookies[settings.CSRF_COOKIE_NAME].value}, HTTP_ORIGIN='https://example.com.archivebox.example', **admin)
assert response.status_code == 403
assert '_auth_user_id' in client.session
for prefix in ('web', 'api', 'snap-0123456789abcdef0123456789abcdef', 'example.com'):
    isolated = Client(enforce_csrf_checks=True)
    isolated.cookies['archivebox_admin_logged_in'] = '1'
    response = isolated.get('/accounts/login/', HTTP_HOST=f'{prefix}.archivebox.example', secure=True)
    assert response.status_code in (301, 302), (prefix, response.status_code)
    assert response.url.startswith('https://admin.archivebox.example/accounts/login/'), response.url
    assert not response.cookies
# The one-bit hint alone never logs a user into the admin hostname.
anonymous = Client()
anonymous.cookies['archivebox_admin_logged_in'] = '1'
response = anonymous.get('/admin/', **admin)
assert response.status_code == 302 and '/admin/login/' in response.url
print('HTTPS_BOUNDARIES_OK')
"""
    result = run_archivebox_cmd(["manage", "shell", "-c", script], cwd=initialized_archive, env=env, default_cli_env=True)
    assert result.returncode == 0, result.stderr or result.stdout
    assert isinstance(result.stdout, str) and "HTTPS_BOUNDARIES_OK" in result.stdout
