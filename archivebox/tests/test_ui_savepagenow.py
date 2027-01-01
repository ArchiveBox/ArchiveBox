"""Integration tests for /web/https://... shortcut (Save Page Now)."""

import subprocess
import sys
import textwrap
from pathlib import Path

from archivebox.tests.conftest import cli_env, create_test_url


ADMIN_HOST = "admin.archivebox.localhost:5797"


def _run_savepagenow_script(
    initialized_archive: Path,
    request_url: str,
    expected_url: str,
    *,
    login: bool,
    public_add_view: bool,
    host: str,
):
    script = textwrap.dedent(
        f"""
        import os

        os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'archivebox.core.settings')

        from archivebox.config.django import setup_django
        setup_django()

        from django.contrib.auth import get_user_model
        from django.test import Client
        from archivebox.core.models import Snapshot

        client = Client(enforce_csrf_checks=True)
        if {login!r}:
            from django.contrib.auth.models import Permission
            user = get_user_model().objects.create_user(username='tester', password='pw', is_staff=True)
            user.user_permissions.add(Permission.objects.get(content_type__app_label='crawls', codename='add_crawl'))
            client.force_login(user)

        if {public_add_view!r} and not {login!r}:
            from archivebox.crawls.models import Crawl

            # The snapshot host redirects to staff sign-in without starting a capture.
            for blocked in ("https://github.com/login", "https://mail.google.com/mail/u/0/"):
                denied = client.get('/web/' + blocked, HTTP_HOST={host!r}, secure=False,
                    HTTP_SEC_FETCH_SITE='none', HTTP_SEC_FETCH_MODE='navigate', HTTP_SEC_FETCH_DEST='document', HTTP_SEC_FETCH_USER='?1')
                assert denied.status_code == 302, (blocked, denied.status_code)
            assert not Crawl.objects.exists() and not Snapshot.objects.exists()

        target_url = {request_url!r}

        resp = client.get('/web/' + target_url, HTTP_HOST={host!r}, secure=False,
            HTTP_SEC_FETCH_SITE='none', HTTP_SEC_FETCH_MODE='navigate', HTTP_SEC_FETCH_DEST='document', HTTP_SEC_FETCH_USER='?1')
        if not {login!r}:
            assert resp.status_code == 302
            assert resp["Location"].startswith("http://{ADMIN_HOST}/web/")
            assert not Crawl.objects.exists() and not Snapshot.objects.exists()
            raise SystemExit(0)
        if {login!r}:
            from lxml.html import fromstring
            from archivebox.crawls.models import Crawl
            assert resp.status_code == 200, resp.status_code
            assert not Crawl.objects.exists() and not Snapshot.objects.exists()
            form = fromstring(resp.content).forms[0]
            assert form.action == '/add/'
            assert form.fields['savepagenow'] == {expected_url!r}
            # The former success fixture ends in "-auth", which is intentionally
            # excluded by Login & logout even for signed-in Anonymous captures.
            blocked = dict(form.form_values())
            blocked['savepagenow'] = 'https://example.com/savepagenow-auth'
            assert client.post(form.action, blocked, HTTP_HOST={host!r}, secure=False).status_code == 403
            assert not Crawl.objects.exists() and not Snapshot.objects.exists()
            resp = client.post(form.action, dict(form.form_values()), HTTP_HOST={host!r}, secure=False)
        assert resp.status_code == 302, resp.status_code

        snapshot = Snapshot.objects.filter(url={expected_url!r}).order_by('-created_at').first()
        if snapshot is None:
            raise AssertionError(
                "snapshot not created; status=%s location=%s count=%s"
                % (
                    resp.status_code,
                    resp.get('Location'),
                    Snapshot.objects.count(),
                )
            )
        assert snapshot.crawl.persona.name == 'Anonymous'
        assert snapshot.permissions == 'public'
        assert resp['Location'] == f"http://web.archivebox.localhost:5797/{{snapshot.url_path}}", resp['Location']

        resp2 = client.get('/web/' + target_url, HTTP_HOST={host!r})
        assert resp2.status_code == 302, resp2.status_code
        assert Snapshot.objects.filter(url={expected_url!r}).count() == 1
        assert resp2['Location'] == f"http://web.archivebox.localhost:5797/{{snapshot.url_path}}", resp2['Location']
        """,
    )

    env = cli_env(
        disable_extractors=True,
        PUBLIC_ADD_VIEW="True" if public_add_view else "False",
    )

    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=initialized_archive,
        env=env,
        text=True,
        capture_output=True,
        timeout=60,
    )


def _run_savepagenow_not_found_script(initialized_archive: Path, request_url: str):
    script = textwrap.dedent(
        f"""
        import os

        os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'archivebox.core.settings')

        from archivebox.config.django import setup_django
        setup_django()

        from django.test import Client
        from archivebox.core.models import Snapshot

        client = Client(enforce_csrf_checks=True)
        target_url = {request_url!r}

        resp = client.get('/web/' + target_url, HTTP_HOST='web.archivebox.localhost:5797')
        assert resp.status_code == 302, resp.status_code
        assert resp['Location'] == f'http://{ADMIN_HOST}/web/' + target_url
        assert Snapshot.objects.count() == 0
        """,
    )

    env = cli_env(disable_extractors=True, PUBLIC_ADD_VIEW="False")

    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=initialized_archive,
        env=env,
        text=True,
        capture_output=True,
        timeout=60,
    )


def _run_onedomain_api_archive_script(initialized_archive: Path, request_url: str):
    script = textwrap.dedent(
        f"""
        import os

        os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'archivebox.core.settings')

        from archivebox.config.django import setup_django
        setup_django()

        from django.http import HttpResponse
        from django.contrib.auth import get_user_model
        from django.test import Client, RequestFactory
        from archivebox.core.middleware import HostRoutingMiddleware
        from archivebox.core.models import Snapshot

        seen = {{}}

        def downstream(request):
            seen['config'] = request.archivebox_config
            return HttpResponse('ok')

        probe = RequestFactory().get('/probe', HTTP_HOST='digestbox.io', secure=True)
        probe_resp = HostRoutingMiddleware(downstream)(probe)
        assert probe_resp.status_code == 200
        assert seen['config'].SERVER_SECURITY_MODE == 'safe-onedomain-nojsreplay'
        assert seen['config'].USES_SUBDOMAIN_ROUTING is False

        client = Client(enforce_csrf_checks=True)
        target_url = {request_url!r}

        api_resp = client.get('/api/archive/' + target_url, HTTP_HOST='digestbox.io', secure=True)
        assert api_resp.status_code == 302, api_resp.status_code
        expected_web_url = 'https://digestbox.io/web/' + target_url
        assert api_resp['Location'] == expected_web_url, api_resp['Location']

        web_resp = client.get('/web/' + target_url, HTTP_HOST='digestbox.io', secure=True)
        from lxml.html import fromstring
        assert web_resp.status_code == 200, web_resp.status_code
        guest = fromstring(web_resp.content).forms[0]
        login_resp = client.post('/web/' + target_url, {{**dict(guest.form_values()), 'save_as': 'default'}},
                                 HTTP_HOST='digestbox.io', secure=True, HTTP_ORIGIN='https://digestbox.io')
        assert login_resp.status_code == 302, login_resp.status_code
        expected_login_url = 'https://digestbox.io/admin/login/?next=/web/' + target_url
        assert login_resp['Location'] == expected_login_url, login_resp['Location']
        assert login_resp['Location'] != expected_web_url
        assert Snapshot.objects.count() == 0

        user = get_user_model().objects.create_superuser(username='tester', password='pw')
        from archivebox.api.auth import get_or_create_api_token
        token = get_or_create_api_token(user)

        token_resp = client.post(
            '/api/v1/auth/check_api_token',
            data={{'token': token.token}},
            content_type='application/json',
            HTTP_HOST='digestbox.io',
            secure=True,
        )
        assert token_resp.status_code == 200, token_resp.content
        assert token_resp.json()['success'] is True

        tag_resp = client.post(
            '/api/v1/core/tags/create/',
            data={{'name': 'browser-extension'}},
            content_type='application/json',
            HTTP_X_ARCHIVEBOX_API_KEY=token.token,
            HTTP_HOST='digestbox.io',
            secure=True,
        )
        assert tag_resp.status_code == 200, tag_resp.content
        assert tag_resp.json()['success'] is True

        client.force_login(user)
        auth_resp = client.get('/web/' + target_url, HTTP_HOST='digestbox.io', secure=True,
            HTTP_SEC_FETCH_SITE='none', HTTP_SEC_FETCH_MODE='navigate', HTTP_SEC_FETCH_DEST='document', HTTP_SEC_FETCH_USER='?1')
        from lxml.html import fromstring
        from archivebox.crawls.models import Crawl
        assert auth_resp.status_code == 200, auth_resp.status_code
        assert not Crawl.objects.exists() and not Snapshot.objects.exists()
        form = fromstring(auth_resp.content).forms[0]
        assert form.action == '/add/'
        assert form.fields['savepagenow'] == target_url
        assert b'requestSubmit' not in auth_resp.content
        assert form.xpath('.//button[@autofocus]/@value') == ['anonymous']
        assert form.xpath('.//button[@value="default"]')
        clicked = {{**dict(form.form_values()), 'save_as': 'default'}}
        assert client.post(form.action, clicked, HTTP_HOST='digestbox.io', secure=True, HTTP_ORIGIN='https://other.example').status_code == 403
        assert not Crawl.objects.exists() and not Snapshot.objects.exists()
        auth_resp = client.post(form.action, clicked, HTTP_HOST='digestbox.io', secure=True, HTTP_ORIGIN='https://digestbox.io')
        assert auth_resp.status_code == 302, auth_resp.status_code
        snapshot = Snapshot.objects.filter(url=target_url).order_by('-created_at').first()
        assert snapshot is not None
        assert snapshot.crawl.persona.name == 'Default'
        assert snapshot.crawl.created_by == user
        assert auth_resp['Location'] == f"https://digestbox.io/{{snapshot.url_path}}", auth_resp['Location']
        """,
    )

    env = cli_env(
        disable_extractors=True,
        BASE_URL="",
        SERVER_SECURITY_MODE="auto",
        PUBLIC_ADD_VIEW="False",
    )

    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=initialized_archive,
        env=env,
        text=True,
        capture_output=True,
        timeout=60,
    )


def _run_savepagenow_via_web_host_redirect_script(initialized_archive: Path, request_url: str, expected_url: str):
    script = textwrap.dedent(
        f"""
        import os

        os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'archivebox.core.settings')

        from archivebox.config.django import setup_django
        setup_django()

        from django.test import Client
        from django.contrib.auth import get_user_model
        from archivebox.core.models import Snapshot

        client = Client(enforce_csrf_checks=True)
        from django.contrib.auth.models import Permission
        user = get_user_model().objects.create_user(username='tester', password='pw', is_staff=True)
        user.user_permissions.add(Permission.objects.get(content_type__app_label='crawls', codename='add_crawl'))
        client.force_login(user)

        target_url = {request_url!r}

        resp = client.get('/web/' + target_url, HTTP_HOST='web.archivebox.localhost:5797')
        assert resp.status_code == 302, resp.status_code
        assert resp['Location'] == f'http://{ADMIN_HOST}/web/' + target_url

        resp2 = client.get('/web/' + target_url, HTTP_HOST={ADMIN_HOST!r}, secure=False,
            HTTP_SEC_FETCH_SITE='none', HTTP_SEC_FETCH_MODE='navigate', HTTP_SEC_FETCH_DEST='document', HTTP_SEC_FETCH_USER='?1')
        from lxml.html import fromstring
        from archivebox.crawls.models import Crawl
        assert resp2.status_code == 200, resp2.status_code
        assert not Crawl.objects.exists() and not Snapshot.objects.exists()
        form = fromstring(resp2.content).forms[0]
        assert form.action == '/add/'
        assert form.fields['savepagenow'] == {expected_url!r}
        resp2 = client.post(form.action, dict(form.form_values()), HTTP_HOST={ADMIN_HOST!r}, secure=False)
        assert resp2.status_code == 302, resp2.status_code

        snapshot = Snapshot.objects.filter(url={expected_url!r}).order_by('-created_at').first()
        assert snapshot is not None
        assert snapshot.crawl.persona.name == 'Anonymous'
        assert resp2['Location'] == f"http://web.archivebox.localhost:5797/{{snapshot.url_path}}", resp2['Location']
        assert Snapshot.objects.filter(url={expected_url!r}).count() == 1
        """,
    )

    env = cli_env(disable_extractors=True, PUBLIC_ADD_VIEW="False")

    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=initialized_archive,
        env=env,
        text=True,
        capture_output=True,
        timeout=60,
    )


def _run_savepagenow_existing_snapshot_script(initialized_archive: Path, request_url: str, stored_url: str):
    script = textwrap.dedent(
        f"""
        import os

        os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'archivebox.core.settings')

        from archivebox.config.django import setup_django
        setup_django()

        from django.test import Client
        from archivebox.core.models import Snapshot
        from archivebox.crawls.models import Crawl
        from archivebox.base_models.models import get_or_create_system_user_pk

        target_url = {request_url!r}
        stored_url = {stored_url!r}
        created_by_id = get_or_create_system_user_pk()
        crawl = Crawl.objects.create(urls=stored_url, created_by_id=created_by_id)
        snapshot = Snapshot.objects.create(url=stored_url, crawl=crawl)

        client = Client(enforce_csrf_checks=True)
        resp = client.get('/web/' + target_url, HTTP_HOST='web.archivebox.localhost:5797')
        assert resp.status_code == 302, resp.status_code
        assert resp['Location'] == f"http://web.archivebox.localhost:5797/{{snapshot.url_path}}", resp['Location']
        """,
    )

    env = cli_env(disable_extractors=True, PUBLIC_ADD_VIEW="False")

    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=initialized_archive,
        env=env,
        text=True,
        capture_output=True,
        timeout=60,
    )


def test_web_add_creates_and_reuses_snapshot_logged_in(initialized_archive):
    """/web/https://... should work for authenticated users even when public add is off."""
    url = create_test_url(domain="example.com", path="savepagenow-article")
    request_url = url.replace("https://", "")
    result = _run_savepagenow_script(initialized_archive, request_url, url, login=True, public_add_view=False, host=ADMIN_HOST)
    assert result.returncode == 0, f"SavePageNow shortcut (logged-in) test failed.\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"


def test_web_add_redirects_guests_to_sign_in(initialized_archive):
    """/web/https://... requires staff even when PUBLIC_ADD_VIEW is enabled."""
    url = create_test_url(domain="example.com", path="savepagenow-public")
    request_url = url
    result = _run_savepagenow_script(
        initialized_archive,
        request_url,
        url,
        login=False,
        public_add_view=True,
        host="web.archivebox.localhost:5797",
    )
    assert result.returncode == 0, f"SavePageNow shortcut (public add) test failed.\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"


def test_web_add_requires_login_when_public_off(initialized_archive):
    """/web/https://... should bounce to admin when PUBLIC_ADD_VIEW is false and not logged in."""
    url = create_test_url(domain="example.com", path="savepagenow-404")
    request_url = url
    result = _run_savepagenow_not_found_script(initialized_archive, request_url)
    assert result.returncode == 0, f"SavePageNow shortcut (no public add) test failed.\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"


def test_onedomain_api_archive_requires_login_without_redirect_loop(initialized_archive):
    """An ordinary DNS host in auto mode must keep the API shortcut on one origin."""
    url = create_test_url(domain="example.com", path="savepagenow-onedomain")
    result = _run_onedomain_api_archive_script(initialized_archive, url)
    assert result.returncode == 0, (
        f"SavePageNow shortcut (one-domain API redirect) test failed.\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )


def test_web_add_redirects_to_admin_and_creates_when_logged_in(initialized_archive):
    """/web/https://... on web host should redirect to admin host and create when the user is logged in there."""
    url = create_test_url(domain="example.com", path="savepagenow-web-admin")
    result = _run_savepagenow_via_web_host_redirect_script(initialized_archive, url, url)
    assert result.returncode == 0, (
        f"SavePageNow shortcut (web->admin redirect) test failed.\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )


def test_web_add_redirects_existing_snapshot_when_public_off(initialized_archive):
    """/web/https://... should redirect to existing snapshot even when public add is off and not logged in."""
    url = create_test_url(domain="example.com", path="savepagenow-existing")
    request_url = url.replace("https://", "")
    result = _run_savepagenow_existing_snapshot_script(initialized_archive, request_url, url)
    assert result.returncode == 0, (
        f"SavePageNow shortcut (existing snapshot) test failed.\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
