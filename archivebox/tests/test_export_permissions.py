"""Export authorization through real API requests and native export processes."""

import json
from pathlib import Path

import pytest

from archivebox.api.models import APIToken
from archivebox.core.models import Snapshot
from archivebox.crawls.models import Crawl
from archivebox.tests.conftest import ADMIN_TEST_HOST, run_python_cwd


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("format", ["wacz", "html_zip", "html"])
@pytest.mark.parametrize("api", [True, False])
def test_direct_archive_export_reviews_mixed_captures(admin_client, admin_user, format, api):
    from archivebox.machine.models import Process
    from archivebox.personas.models import Persona

    records = json.loads((Path(__file__).parent / "fixtures/original-domain/captures.json").read_text())
    anonymous = Persona.get_or_create_named("Anonymous")
    persona = Persona.get_or_create_named("Default")
    safe = Crawl.objects.create(urls=records[0]["url"], persona=anonymous, created_by=admin_user)
    logged_in = Crawl.objects.create(urls=records[1]["url"], persona=persona, created_by=admin_user)
    Snapshot.objects.create(crawl=safe, url=records[0]["url"], config={"PERMISSIONS": "public"})
    Snapshot.objects.create(crawl=logged_in, url=records[1]["url"], config={"PERMISSIONS": "private", "_PERSONA_COOKIES": True})
    Snapshot.objects.create(crawl=safe, url=records[2]["url"], config={"PERMISSIONS": "unlisted"})

    def submit(kind, **fields):
        if api:
            return admin_client.post(
                f"/api/v1/core/snapshots/export/{kind}",
                fields,
                content_type="application/json",
                HTTP_HOST=ADMIN_TEST_HOST,
            )
        return admin_client.post(f"/admin/core/snapshot/export.{kind}", fields, HTTP_HOST=ADMIN_TEST_HOST)

    jobs = Process.objects.filter(worker_type="site-export")
    before = jobs.count()
    response = submit(format, share_action="confirmed", confirmation="unreviewed")
    assert response.status_code == 200, response.content
    review = response.json()
    assert "3 snapshots" in review["review"]
    assert "Unlisted" in review["review"] and "Private" in review["review"] and "Safe to share" in review["review"]
    assert "1 logged-in snapshot" in review["review"] and persona.name in review["review"]
    assert "data-anonymize" in review["review"] and "data-share-consent" in review["review"]
    decision = {"share_action": "confirmed", "confirmation": review["confirmation"]}
    assert "review" in submit("html" if format == "wacz" else "wacz", **decision).json()
    # A different Persona joining the same search must force a fresh decision.
    changed = Persona.get_or_create_named("Hacker News")
    logged_in.persona = changed
    logged_in.save(update_fields=["persona"])
    assert changed.name in submit(format, **decision).json()["review"]
    assert jobs.count() == before
    persona.refresh_from_db()
    changed.refresh_from_db()
    assert persona.burned_at is changed.burned_at is None


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("format", ["wacz", "html_zip"])
def test_public_download_cannot_approve_login_for_other_visitors(client, admin_user, format):
    from archivebox.machine.models import Process
    from archivebox.personas.models import Persona

    url = "https://news.ycombinator.com/"
    crawl = Crawl.objects.create(urls=url, persona=Persona.get_or_create_named("Default"), created_by=admin_user)
    Snapshot.objects.create(crawl=crawl, url=url, config={"PERMISSIONS": "public", "_PERSONA_COOKIES": True})
    endpoint = f"/api/v1/core/snapshots/export/{format}?public_only=1"
    for fields in ({}, {"share_action": "confirmed", "confirmation": "unreviewed"}):
        response = client.post(endpoint, fields, content_type="application/json", HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 403
        assert b"Default" not in response.content and b"confirmation" not in response.content
    assert not Process.objects.filter(worker_type="site-export").exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("authentication", ["anonymous", "session", "token"])
def test_metadata_export_preserves_identity_and_public_filters(client, admin_user, authentication):
    crawl = Crawl.objects.create(urls="https://news.ycombinator.com/", created_by=admin_user)
    snapshots = {
        permission: Snapshot.objects.create(
            url=f"https://news.ycombinator.com/{permission}",
            crawl=crawl,
            config={"PERMISSIONS": permission},
        )
        for permission in ("public", "unlisted", "private")
    }
    headers = {"HTTP_HOST": ADMIN_TEST_HOST}
    if authentication == "session":
        assert client.login(username=admin_user.username, password="testpassword")
    elif authentication == "token":
        headers["HTTP_X_ARCHIVEBOX_API_KEY"] = APIToken.objects.create(created_by=admin_user).token
    response = client.get("/api/v1/core/snapshots/export/jsonl", **headers)
    assert response.status_code == 200
    rows = [json.loads(row) for row in b"".join(response.streaming_content).splitlines()]
    expected = snapshots.values() if authentication != "anonymous" else [snapshots["public"]]
    assert {row["id"] for row in rows} == {str(snapshot.pk) for snapshot in expected}
    if authentication != "anonymous":
        assert response.wsgi_request.user.pk == admin_user.pk
    for query in (
        {"public_only": "1"},
        {"public_only": "1", "permissions": "private"},
        {"public_only": "1", "id__in": ",".join(str(snapshot.pk) for snapshot in snapshots.values())},
        {"public_only": "1", "q": "permissions:private OR permissions:unlisted"},
    ):
        response = client.get("/api/v1/core/snapshots/export/jsonl", query, **headers)
        assert response.status_code == 200, response.content if not response.streaming else response.status_code
        rows = [json.loads(row) for row in b"".join(response.streaming_content).splitlines()]
        assert {row["id"] for row in rows} <= {str(snapshots["public"].pk)}


def test_authenticated_public_export_jobs_and_session_csrf(initialized_archive):
    fixture = Path(__file__).parent / "fixtures/original-domain"
    script = """
import os
from pathlib import Path
os.environ['DATA_DIR'] = str(Path.cwd())
import django
django.setup()
import gzip, io, json, zipfile
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.conf import settings
from django.test import Client
from archivebox.api.models import APIToken
from archivebox.core.models import ArchiveResult, Snapshot
from archivebox.crawls.models import Crawl
from archivebox.machine.models import Machine, Process

user = get_user_model().objects.create_superuser(username='export-owner', password='export-owner')
other = get_user_model().objects.create_superuser(username='other-owner', password='other-owner')
token = APIToken.objects.create(created_by=user)
other_token = APIToken.objects.create(created_by=other)
from archivebox.personas.models import Persona
anonymous_persona = Persona.get_or_create_named('Anonymous')
persona = Persona.get_or_create_named('Default')
crawl = Crawl.objects.create(urls='https://news.ycombinator.com/', created_by=user, persona=anonymous_persona)
logged_in = Crawl.objects.create(urls=crawl.urls, created_by=user, persona=persona)
fixture = Path(FIXTURE_PATH)
saved = []
for index, record in enumerate(json.loads((fixture / 'captures.json').read_text())):
    body = gzip.decompress((fixture / record['file']).read_bytes())
    config = {'PERMISSIONS': ('public', 'unlisted', 'private')[index]}
    if index == 2:
        config['_PERSONA_COOKIES'] = True
    snapshot = Snapshot.objects.create(url=record['url'], crawl=logged_in if index == 2 else crawl, config=config)
    output = snapshot.output_dir / 'dom/output.html'
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(body)
    ArchiveResult.objects.create(snapshot=snapshot, plugin='dom', status='succeeded', output_str='dom/output.html', output_files={'dom/output.html': {'size': len(body), 'mimetype': 'text/html'}})
    saved.append(snapshot)
client = Client(HTTP_HOST='api.archivebox.localhost:5797', enforce_csrf_checks=True)
headers = {'HTTP_X_ARCHIVEBOX_API_KEY': token.token}
jobs = []
for authentication in ('token', 'session'):
    if authentication == 'session':
        page = client.get('/admin/login/', HTTP_HOST='admin.archivebox.localhost:5797')
        assert page.status_code == 200, page.status_code
        assert client.login(username=user.username, password='export-owner')
        # API session POST must enforce the same CSRF check as admin exports.
        denied = client.post('/api/v1/core/snapshots/export/html_zip', '{}', content_type='application/json')
        assert denied.status_code == 403, denied.content
        headers = {'HTTP_X_CSRFTOKEN': client.cookies[settings.CSRF_COOKIE_NAME].value}
    response = client.post('/api/v1/core/snapshots/export/html_zip?public_only=1', '{}', content_type='application/json', **headers)
    assert response.status_code == 202, response.content
    job = response.json()
    assert 'destination' not in job['result']
    process = Process.objects.get(pk=job['id'])
    assert '--public-only' in process.cmd and '--user' in process.cmd
    assert process.cmd[process.cmd.index('--user') + 1] == str(user.pk)
    assert process.wait(timeout=30) == 0, process.stderr_file.read_text()
    anonymous = Client(HTTP_HOST='api.archivebox.localhost:5797')
    for viewer in (client, anonymous):
        response = viewer.get(job['status_url'])
        assert response.status_code == 200, response.content
        assert response.json()['result']['complete']
        assert 'destination' not in response.json()['result']
        assert 'selection_digest' not in response.json()['result']
        response = viewer.get(job['download_url'])
        assert response.status_code == 200, (response.content if not response.streaming else response.status_code, list(Snapshot.objects.values_list('pk','permissions')), viewer.get(job['status_url']).json(), process.cmd)
        with zipfile.ZipFile(io.BytesIO(b''.join(response.streaming_content))) as bundle:
            assert [row['url'] for row in json.loads(bundle.read('pages.json'))] == [saved[0].url]
            links = bundle.read('archivebox-links.js')
            assert all(snapshot.url.encode() not in links for snapshot in saved[1:])
        response.close()
    assert anonymous.post(job['cancel_url']).status_code == 403
    jobs.append(job)
machine = Machine.current()
machine.config = {**machine.config, 'PUBLIC_INDEX': False}
machine.save(update_fields=['config'])
for job in jobs:
    assert anonymous.get(job['status_url']).status_code == 401
    assert anonymous.get(job['download_url']).status_code == 401
machine.config = {**machine.config, 'PUBLIC_INDEX': True}
machine.save(update_fields=['config'])
# Session creation without public_only must retain its owner and private selection.
response = client.post('/api/v1/core/snapshots/export/html_zip', '{}', content_type='application/json', **headers)
assert response.status_code == 200 and 'Logged-in captures' in response.json()['review'], response.content
decision = json.dumps({'share_action': 'confirmed', 'confirmation': response.json()['confirmation']})
endpoint = '/api/v1/core/snapshots/export/html_zip'
response = client.post(endpoint, decision, content_type='application/json', **headers)
assert response.status_code == 202, response.content
assert 'review' in client.post(endpoint, decision, content_type='application/json', **headers).json()
private = response.json()
process = Process.objects.get(pk=private['id'])
assert '--public-only' not in process.cmd
assert process.wait(timeout=30) == 0, process.stderr_file.read_text()
assert anonymous.get(private['status_url']).status_code == 403
assert anonymous.get(private['download_url'], HTTP_X_ARCHIVEBOX_API_KEY=other_token.token).status_code == 403
assert client.get(private['status_url']).status_code == 200
response = client.get(private['download_url'])
assert response.status_code == 200
with zipfile.ZipFile(io.BytesIO(b''.join(response.streaming_content))) as bundle:
    assert {row['url'] for row in json.loads(bundle.read('pages.json'))} == {snapshot.url for snapshot in saved}
response.close()
persona.refresh_from_db()
assert persona.burned_at is None
history = '/admin/core/snapshot/export-jobs/'
admin_host = 'admin.archivebox.localhost:5797'
recent = client.get(history, HTTP_HOST=admin_host)
assert recent.status_code == 200, recent.status_code
assert private['id'] in {item['id'] for item in recent.json()['jobs']}
assert anonymous.get(history, HTTP_HOST=admin_host).status_code == 403
assert anonymous.get(history, HTTP_HOST=admin_host, HTTP_X_ARCHIVEBOX_API_KEY=other_token.token).json()['jobs'] == []
# The worker runs without a request. Its archive must match the staff preview,
# and the finished file must stop being downloadable when a grant is revoked.
reader = get_user_model().objects.create_user(username='export-reader', is_staff=True)
reader.user_permissions.add(Permission.objects.get(content_type__app_label='core', codename='view_snapshot'))
saved[1].shared_with.add(reader)
staff = Client(HTTP_HOST='api.archivebox.localhost:5797', HTTP_X_ARCHIVEBOX_API_KEY=APIToken.objects.create(created_by=reader).token)
endpoint = '/api/v1/core/snapshots/export/html_zip'
assert staff.get(endpoint).json()['count'] == 2
response = staff.post(endpoint, '{}', content_type='application/json')
assert 'Includes unlisted snapshots' in response.json()['review'], response.content
response = staff.post(endpoint, {'share_action': 'confirmed', 'confirmation': response.json()['confirmation']}, content_type='application/json')
assert response.status_code == 202, response.content
job = response.json()
process = Process.objects.get(pk=job['id'])
assert process.wait(timeout=30) == 0, process.stderr_file.read_text()
response = staff.get(job['download_url'])
assert response.status_code == 200, response.status_code
with zipfile.ZipFile(io.BytesIO(b''.join(response.streaming_content))) as bundle:
    assert {row['url'] for row in json.loads(bundle.read('pages.json'))} == {saved[0].url, saved[1].url}
response.close()
saved[1].shared_with.remove(reader)
assert staff.get(job['download_url']).status_code == 409
Path(private['result']['destination'], 'site.zip').unlink()
assert private['id'] not in {item['id'] for item in client.get(history, HTTP_HOST=admin_host).json()['jobs']}
user.is_active = False
user.save(update_fields=['is_active'])
assert anonymous.get(private['download_url'], HTTP_X_ARCHIVEBOX_API_KEY=token.token).status_code == 401
saved[0].config = {'PERMISSIONS': 'private'}
saved[0].save(update_fields=['config'])
for job in jobs:
    response = anonymous.get(job['download_url'])
    assert response.status_code == 409, response.content
print('export-permissions-ok')
""".replace("FIXTURE_PATH", repr(str(fixture)))
    stdout, stderr, code = run_python_cwd(script, cwd=initialized_archive, timeout=90)
    assert code == 0, stdout + stderr
    assert "export-permissions-ok" in stdout
