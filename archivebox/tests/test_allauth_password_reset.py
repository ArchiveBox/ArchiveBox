# ci-runner: hosted
# Mailpit needs Docker, which is unavailable on the stock NAS runners.
"""Exercise password resets and private sharing through delivered SMTP links."""

from archivebox.tests import require, user_manager
import secrets
import subprocess

import pytest
from playwright.sync_api import Page, expect, sync_playwright

from archivebox.tests.conftest import get_free_port, start_archivebox_server, stop_archivebox_process, wait_for_log_count


@pytest.fixture
def mailpit():
    smtp_port, web_port = get_free_port(), get_free_port()
    password = secrets.token_urlsafe(24)
    # Require the credentials saved in System Settings. Only this disposable
    # inbox uses plain SMTP, with both ports bound to loopback.
    container = subprocess.check_output(
        [
            "docker",
            "run",
            "--detach",
            "--rm",
            "-p",
            f"127.0.0.1:{smtp_port}:1025",
            "-p",
            f"127.0.0.1:{web_port}:8025",
            "-e",
            f"MP_SMTP_AUTH=archivebox:{password}",
            "-e",
            "MP_SMTP_AUTH_ALLOW_INSECURE=true",
            "axllent/mailpit:v1.27.8",
        ],
        text=True,
    ).strip()
    try:
        yield smtp_port, password, f"http://127.0.0.1:{web_port}"
    finally:
        subprocess.run(["docker", "rm", "--force", container], check=True, capture_output=True)


@pytest.mark.parametrize(
    "mode,setup",
    [(mode, setup) for mode in ("auto", "safe-onedomain-nojsreplay") for setup in ("restart", "allauth", "django")]
    # Explicit single-domain configuration bypasses the first-run wizard.
    + [("auto", "wizard"), ("auto", "wizard-allauth")],
)
def test_password_reset_from_machine_settings(initialized_archive, browser_runtime, mailpit, mode, setup):
    smtp_port, smtp_password, inbox_url = mailpit
    port = get_free_port()
    workers = 1 if mode == "auto" else 2
    admin_host = "admin.archivebox.localhost" if mode == "auto" else "archivebox.localhost"
    env = {"BASE_URL": f"http://archivebox.localhost:{port}", "SERVER_SECURITY_MODE": mode, "WEB_CONCURRENCY": str(workers)}
    restart = setup in ("restart", "wizard-allauth")
    wizard = setup.startswith("wizard")
    if wizard:
        env.pop("BASE_URL")
    if setup == "allauth":
        env["ALLAUTH_ENABLED"] = "true"
    # Only enabling allauth needs new workers. SMTP also works with Django alone.
    allauth = setup == "allauth" or restart
    base = f"http://{admin_host}:{port}"
    username = "librarian"
    email = "librarian@archivebox.test"
    sender = "notifications@archivebox.test"
    original, scrambled, replacement = (secrets.token_urlsafe(24) for _ in range(3))

    def submit_login(page: Page, password: str) -> None:
        page.locator("#id_login" if allauth else "#id_username").fill(username)
        page.locator("#id_password").fill(password)
        page.get_by_role("button", name="Log in").click()

    def expect_invalid_password(page: Page) -> None:
        if allauth:
            expect(page.locator(".errorlist.nonfield")).to_contain_text("The username and/or password you specified are not correct.")
        else:
            expect(page.locator(".errornote")).to_contain_text("Please enter a correct username and password.")

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        server = start_archivebox_server(initialized_archive, port=port, env=env, log_name="setup.log")
        try:
            page = browser.new_page()
            page.goto(base + "/admin/login/")
            page.locator("#id_username").fill(username)
            if wizard:
                expect(page.locator("#id_email_helptext")).to_contain_text("Required for password reset emails")
                expect(page.locator("#id_email_helptext")).to_contain_text("contact an admin or use the terminal")
                page.get_by_label("Recovery email (optional)").fill(email)
            page.locator("#id_password1").fill(original)
            page.locator("#id_password2").fill(original)
            page.get_by_role("button", name="Create admin and continue").click()
            if not wizard:
                page.locator(".navbar-username").click()
                page.get_by_role("link", name="Account", exact=True).click()
                page.locator("#id_email").fill(email)
                page.locator('button[name="_continue"]').click()
                expect(page.locator(".success")).to_be_visible()

            # Check the anonymous login screen before saving so a preconfigured
            # SMTP server can't mask a failure to pick up the UI changes.
            anonymous = browser.new_page()
            anonymous.goto(base + "/admin/login/")
            help_link = anonymous.get_by_role("link", name="Forgot your password?")
            if setup == "allauth":
                expect(help_link).to_have_attribute("href", "#password-reset-help")
            else:
                expect(anonymous.locator("#login-form")).to_be_visible()
                expect(help_link).to_have_count(0)
            anonymous.close()

            encryption = page.get_by_role("combobox", name="Encryption", exact=True)
            if wizard:
                auth = page.locator('[data-section="auth"] > summary')
                expect(auth).to_contain_text("SMTP")
                auth.click()
                expect(page.get_by_label("SMTP host", exact=True)).to_be_visible()
                for width in (390, 1280):
                    page.set_viewport_size({"width": width, "height": 844})
                    assert page.locator("[data-smtp]").evaluate("el => el.scrollWidth <= el.clientWidth")
                expect(encryption).to_have_value("tls")
                encryption.select_option("ssl")
                expect(page.locator('input[data-config-key="EMAIL_PORT"]')).to_have_value("465")
            else:
                page.locator(".library-tools summary").click()
                page.get_by_role("link", name="System Settings", exact=True).click()
                page.get_by_role("tab", name="Authentication", exact=True).click()
                page.get_by_role("tabpanel", name="Authentication").locator(".plugin-advanced > summary").click()
            page.locator('input[data-config-key="ALLAUTH_ENABLED"]').set_checked(allauth)
            page.locator('input[data-config-key="EMAIL_HOST"]').fill("127.0.0.1")
            page.locator('input[data-config-key="EMAIL_PORT"]').fill(str(smtp_port))
            page.locator('input[data-config-key="EMAIL_HOST_USER"]').fill("archivebox")
            page.locator('input[data-config-key="EMAIL_HOST_PASSWORD"]').fill(smtp_password)
            page.locator('input[data-config-key="DEFAULT_FROM_EMAIL"]').fill(sender)
            if wizard:
                encryption.select_option("none")
                expect(page.locator('input[data-config-key="EMAIL_PORT"]')).to_have_value(str(smtp_port))
                # Finish saves the persona and machine with fetch before
                # navigating back to the same admin URL. Wait for that actual
                # navigation, not the document that still contains the wizard.
                with page.expect_event("framenavigated", predicate=lambda frame: frame == page.main_frame) as navigation:
                    page.locator("#archivebox-setup-review").click()
                assert navigation.value.url == base + "/admin/"
                page.wait_for_load_state("domcontentloaded")
                expect(page.locator("#archivebox-setup-wizard")).to_have_count(0)
            else:
                page.locator('input[data-config-key="EMAIL_USE_TLS"]').uncheck()
                page.locator('button[name="_continue"]').click()
                expect(page.locator(".success")).to_be_visible()
            assert smtp_password not in page.content()
            log = initialized_archive / "logs/worker_uvicorn.log"
            if restart:
                wait_for_log_count(log, "Application shutdown complete.", workers)
                wait_for_log_count(log, "Application startup complete.", 2 * workers)

            page.locator(".navbar-username").click()
            page.get_by_role("link", name="Reset password", exact=True).click()
            if restart:
                # Switching authentication backends invalidates the original Django session.
                submit_login(page, original)
            page.locator("#id_old_password").fill(original)
            page.locator("#id_new_password1").fill(scrambled)
            page.locator("#id_new_password2").fill(scrambled)
            page.get_by_role("button", name="Change my password").click()
            expect(page).to_have_url(base + "/admin/password_change/done/")
            page.close()

            page = browser.new_page()
            page.goto(base + "/admin/login/")
            if not allauth:
                summary = page.get_by_text("Troubleshooting", exact=True)
                commands = page.locator("details.login-help pre")
                expect(commands).to_be_hidden()
                for width in (1280, 390):
                    page.set_viewport_size({"width": width, "height": 844})
                    summary.click()
                    expect(commands).to_be_visible()
                    expect(commands).to_contain_text("docker compose exec archivebox archivebox manage createsuperuser")
                    expect(commands).to_contain_text("archivebox manage changepassword <username>")
                    assert commands.evaluate("el => el.scrollWidth <= el.clientWidth")
                    summary.click()
                    expect(commands).to_be_hidden()
            submit_login(page, original)
            expect_invalid_password(page)
            expect(page.get_by_role("link", name="Forgot your password?")).to_have_attribute(
                "href",
                "/accounts/password/reset/" if allauth else "/accounts/password_reset/",
            )
            page.get_by_role("link", name="Forgot your password?").click()
            page.locator("#id_email").fill(email)
            page.get_by_role("button", name="Reset My Password").click()
            expect(
                page.get_by_text("We have sent you an email" if allauth else "We’ve emailed you instructions", exact=False),
            ).to_be_visible()

            # Click the link as delivered so a wrong scheme, hostname, port or
            # token fails the test even when the reset request returned success.
            page.goto(inbox_url)
            page.get_by_text("Password Reset Email" if allauth else "Password reset on", exact=False).click()
            expect(page.get_by_role("link", name=email, exact=True)).to_be_visible()
            expect(page.get_by_role("link", name=sender, exact=True)).to_be_visible()
            reset_path = "/accounts/password/reset/key/" if allauth else "/accounts/reset/"
            link = page.locator(f'a[href^="{base}{reset_path}"]')
            with page.expect_popup() as popup:
                link.click()
            reset = popup.value
            reset.locator("#id_password1" if allauth else "#id_new_password1").fill(replacement)
            reset.locator("#id_password2" if allauth else "#id_new_password2").fill(replacement)
            reset.get_by_role("button", name="Change Password" if allauth else "Change my password").click()
            expect(reset.get_by_text("Your password is now changed." if allauth else "Your password has been set.")).to_be_visible()

            # A new context can't inherit the admin or reset session.
            login = browser.new_page()
            login.goto(base + "/admin/")
            submit_login(login, scrambled)
            expect_invalid_password(login)
            submit_login(login, replacement)
            expect(login.locator(".navbar-username")).to_have_text(username)
            expect(login).to_have_url(base + "/admin/")
            assert log.read_text().count("Application shutdown complete.") == (workers if restart else 0)
            browser.close()
        finally:
            stop_archivebox_process(server)


def test_email_sharing_without_allauth(initialized_archive, mailpit):
    from archivebox.tests.conftest import run_archivebox_cmd

    port, password, inbox = mailpit
    env = {
        "ALLAUTH_ENABLED": "False",
        "EMAIL_HOST": "127.0.0.1",
        "EMAIL_PORT": str(port),
        "EMAIL_HOST_USER": "archivebox",
        "EMAIL_HOST_PASSWORD": password,
        "EMAIL_USE_TLS": "False",
        "BASE_URL": "http://testserver",
        "SERVER_SECURITY_MODE": "safe-onedomain-nojsreplay",
    }
    script = """
from urllib.parse import urlsplit
import requests
from lxml.html import fromstring
from django.contrib.auth.models import User
from django.test import Client
from archivebox.core.models import Snapshot, ShareInvitation
from archivebox.crawls.models import Crawl

owner = User.objects.create_superuser('archivist', password='library-access-497')
staff = Client()
assert staff.login(username=owner.username, password='library-access-497')
url = 'https://www.archives.gov/research'
crawl = Crawl.objects.create(urls=url, created_by=owner)
paper = Snapshot.objects.create(crawl=crawl, url=url, title='Research & <Collections>', config={'PERMISSIONS': 'private'})
endpoint = f'/admin/core/snapshot/{paper.pk}/set-permissions/'
assert b'data-send-email' in staff.get('/admin/core/snapshot/').content

def send(email):
    result = staff.post(endpoint, {'email':email})
    assert result.status_code == 200, result.content
    api = INBOX + '/api/v1/'
    message = next(m for m in requests.get(api+'messages').json()['messages'] if m['To'][0]['Address'] == email)
    assert message['MessageID'].endswith('@testserver'), message['MessageID']
    delivered = requests.get(api+'message/'+message['ID']).json()
    link = delivered['Text'].strip().splitlines()[-1]
    content = fromstring(delivered['HTML'])
    assert paper.title in content.text_content() and paper.title in delivered['Text']
    assert set(content.xpath('//a/@href')) == {link}
    assert content.xpath('//a[normalize-space(.)="archives.gov"]/@href') == [link]
    assert '/research' not in delivered['HTML'] and '/research' not in delivered['Text']
    for body in (content.text_content(), delivered['Text']):
        assert 'a saved copy of a web page' not in body
        if result.json()['invitation']:
            assert 'create a guest account' in body and email in body
        else:
            assert 'Anyone with this link' in body and email not in body
    assert ('Accept invitation' if result.json()['invitation'] else 'View snapshot') in content.text_content()
    assert urlsplit(link).netloc == 'testserver'
    return urlsplit(link).path, result.json()['invitation']

guest = Client()
path, invitation = send('leah@history.example.org')
assert invitation and guest.get(path).status_code == 200
assert staff.post(endpoint, {'cancel_invitation': invitation}).status_code == 200
assert guest.get(path).status_code == 404
email = 'nora@history.example.org'
path, invitation = send(email)
assert b'Create your account' in guest.get(path).content
assert not paper.shared_with.exists()
credentials = {'username':'nora','password1':'researcher-L3af-928', 'password2':'researcher-L3af-928'}
assert guest.post(path, credentials).status_code == 302
user = User.objects.get(email=email)
assert user.is_active and not user.is_staff and paper.shared_with.get() == user
assert guest.get(path).status_code == 404
assert guest.login(username='nora', password=credentials['password1'])
assert guest.get('/admin/core/snapshot/').status_code == 302
assert str(paper.pk) in guest.get('/public/').content.decode()
assert staff.post(endpoint, {'permissions':'unlisted'}).status_code == 200
assert not ShareInvitation.objects.exists()
path, invitation = send('elena@history.example.org')
assert invitation is None and str(paper.pk) in path, path
assert Client().get(path, follow=True).status_code == 200
""".replace("INBOX", repr(inbox))
    result = run_archivebox_cmd(["manage", "shell", "-c", script], cwd=initialized_archive, env=env, default_cli_env=True)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "model,scenario",
    [
        ("snapshot", "signup"),
        ("snapshot", "login"),
        ("snapshot", "change"),
        ("folder", "signup"),
        ("folder", "login"),
        ("folder", "revoke"),
        ("folder", "preview"),
        ("folder", "change"),
    ],
)
@pytest.mark.parametrize("mode", ["auto", "safe-onedomain-nojsreplay"])
def test_private_email_invitation(live_server, browser_runtime, admin_user, settings, mailpit, model, scenario, mode):
    from urllib.parse import parse_qs, urlsplit

    import requests

    from archivebox.config.common import get_config
    from archivebox.core.models import Folder, Snapshot
    from archivebox.crawls.models import Crawl
    from archivebox.tests.conftest import set_machine_config, set_persona_cookies
    from archivebox.tests.test_snapshot_output_stacks import IMAGE_FIXTURE, save_response_image

    port, password, inbox = mailpit
    server_port = urlsplit(live_server.url).port
    base = f"http://archivebox.localhost:{server_port}" if mode == "auto" else live_server.url
    admin = f"http://admin.archivebox.localhost:{server_port}" if mode == "auto" else base
    overrides = {"BASE_URL": base, "SERVER_SECURITY_MODE": mode}
    settings.CONFIG = get_config(overrides=overrides)
    set_machine_config(
        **overrides,
        EMAIL_HOST="127.0.0.1",
        EMAIL_PORT=port,
        EMAIL_HOST_USER="archivebox",
        EMAIL_HOST_PASSWORD=password,
        EMAIL_USE_TLS=False,
    )
    email = "leah@history.example.org"
    guest_password = secrets.token_urlsafe(20)
    if scenario == "login":
        user_manager().create_user(username="leah", email=email, password=guest_password)
    folder = (
        Folder.objects.create(name="Smithsonian collections", created_by=admin_user, permissions="private") if model == "folder" else None
    )
    url = "https://www.si.edu/"
    crawl = Crawl.objects.create(urls=url, created_by=admin_user)
    snapshot = Snapshot.objects.create(
        crawl=crawl,
        folder=folder,
        url=url,
        title="Smithsonian Institution",
        config={"PERMISSIONS": "private"},
        status=Snapshot.StatusChoices.SEALED,
    )
    set_persona_cookies(crawl, "www.si.edu")
    save_response_image(snapshot)
    record = folder or snapshot

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_context(base_url=admin, viewport={"width": 390, "height": 844}).new_page()
        page.goto("/admin/login/")
        page.locator("#id_username").fill(admin_user.username)
        page.locator("#id_password").fill("testpassword")
        page.locator('input[type="submit"]').click()

        requests_seen = []
        page.on("request", lambda request: requests_seen.append(request.url))

        def open_share():
            if scenario == "change":
                page.goto(f"/admin/core/{model}/{record.pk}/change/")
                page.get_by_role("button", name="Share", exact=True).click()
            elif folder and scenario != "revoke":
                page.set_viewport_size({"width": 1280, "height": 900})
                page.goto("/admin/core/snapshot/")
                # The sidebar renders before the streamed Library results.
                # Wait for the capture being shared before targeting its folder.
                expect(page.locator(f'tr[data-snapshot-id="{snapshot.pk}"]')).to_be_visible()
                sidebar = page.locator("#folder-sidebar")
                sidebar.get_by_role("link", name=folder.name, exact=True).hover()
                actions = sidebar.get_by_role("button", name=f"Actions for {folder.name}", exact=True)
                actions.click()
                expect(actions).to_have_attribute("aria-expanded", "true")
                menu = sidebar.get_by_role("menu", name=folder.name, exact=True)
                menu.get_by_role("menuitem", name="Share", exact=True).click()
            else:
                page.goto(f"/admin/core/{record._meta.model_name}/")
                row = page.locator("tbody tr").filter(has_text=folder.name if folder else snapshot.title)
                row.locator(".snapshot-permissions-button:visible, .snapshot-row-permission:visible").first.click()

        open_share()
        add_person = page.get_by_role("combobox", name="Add person")
        address = page.get_by_label("Email address")
        expect(add_person).to_be_visible()
        dialog = page.get_by_role("dialog", name="Share")
        edit_snapshots = dialog.get_by_role("link", name="Edit individual snapshot permissions")
        expect(dialog.locator(".share-scope")).to_have_count(0)
        expect(dialog.get_by_label("Owner", exact=True)).to_have_value(str(admin_user.pk))
        if folder:
            expect(dialog.locator(".abx-share-heading")).to_be_visible()
            expect(dialog.locator(".abx-share-heading")).to_have_text(f"Share: Folder {folder.name}")
            assert parse_qs(urlsplit(require(edit_snapshots.get_attribute("href"))).query)["folder"] == [str(folder.pk)]
        else:
            expect(edit_snapshots).to_have_count(0)
        expect(address).to_be_hidden()
        add_person.select_option(label="Email…")
        expect(address).to_be_focused()
        page.get_by_role("button", name="Cancel email").click()
        expect(address).to_be_hidden()
        expect(add_person).to_be_focused()
        add_person.select_option(label="Email…")
        address.fill(email)
        # Sharing must never run a potentially expensive check for an empty folder.
        assert not any("intent=empty_only" in url for url in requests_seen)
        copied = None
        if folder:
            copied = page.get_by_label("Share URL").input_value(timeout=3000)
            expect(page.get_by_role("button", name="Copy link", exact=True)).to_be_visible()
            staff = page.context.new_page()
            staff.goto(copied)
            assert parse_qs(urlsplit(staff.url).query)["folder"] == [str(folder.pk)]
            expect(staff.locator("#result_list")).to_contain_text(snapshot.title)
            staff.close()
        page.get_by_role("button", name="Invite", exact=True).click()
        expect(dialog.locator(".share-audience")).to_contain_text(email)
        dialog.get_by_role("checkbox").check()
        dialog.get_by_role("button", name="Share anyway").click()
        expect(page.get_by_text("Invitation sent")).to_be_visible()
        expect(address).to_be_hidden()
        expect(add_person).to_be_visible()
        api = inbox + "/api/v1/"
        (message,) = requests.get(api + "messages").json()["messages"]
        assert message["To"][0]["Address"] == email
        delivered = requests.get(api + "message/" + message["ID"]).json()
        link = delivered["Text"].strip().splitlines()[-1]
        visitor = browser.new_context().new_page()
        visitor.goto(inbox + "/view/" + message["ID"] + ".html")
        expect(visitor.get_by_role("heading")).to_have_text(folder.name if folder else snapshot.title)
        expect(visitor.get_by_text(email, exact=True)).to_be_visible()
        expect(visitor.get_by_text("…", exact=True)).to_have_count(0)
        assert "…" not in delivered["Text"].splitlines()
        action = visitor.get_by_role("link", name="Accept invitation")
        expect(action).to_have_attribute("href", link)
        preview = visitor.get_by_role("link", name=snapshot.title, exact=True)
        preview_link = preview.get_attribute("href")
        if scenario == "preview":
            preview.click()
        else:
            action.click()
        folder_url = None
        second = None
        if scenario == "revoke":
            expect(visitor.get_by_role("heading", name="Create your account")).to_be_visible()
            revoke = page.get_by_role("button", name=f"Revoke invitation for {email}")
            revoke.click()
            dialog.locator("[data-share-save]").click()
            expect(dialog.locator("[data-share-save]")).to_be_hidden()
            expect(revoke).to_have_count(0)
            assert require(visitor.reload()).status == 404
        else:
            if scenario in ("signup", "preview", "change"):
                visitor.locator('[name="username"]').fill("leah")
                visitor.locator('[name="password1"]').fill(guest_password)
                visitor.locator('[name="password2"]').fill(guest_password)
                visitor.get_by_role("button", name="Sign up").click()
            visitor.locator('[name="username"]').fill("leah")
            visitor.locator('[name="password"]').fill(guest_password)
            visitor.locator('[name="password"]').press("Enter")
            if scenario == "login":
                visitor.get_by_role("button", name="Accept invitation").click()
            if folder:
                # Only a preview should bypass the folder listing after acceptance.
                folder_url = f"{admin}/public/?folder={folder.pk}"
                if scenario != "preview":
                    expect(visitor).to_have_url(folder_url)
                # A copied link can be used from another browser after signing in.
                # Only the email invitation added the grant.
                second = browser.new_page()
                assert copied is not None
                second.goto(copied)
                second.locator('[name="username"]').fill("leah")
                second.locator('[name="password"]').fill(guest_password)
                second.locator('[name="password"]').press("Enter")
                expect(second).to_have_url(folder_url)
                expect(second.get_by_text(snapshot.title, exact=True).first).to_be_visible()
                if scenario != "preview":
                    visitor.get_by_text(snapshot.title, exact=True).first.click()
            expect(visitor.locator(".header-url-text")).to_have_attribute("href", url)
            expect(visitor.locator(".header-url-edit")).to_have_count(0)
            # The viewer and its stored output are separate authorized requests.
            image = visitor.locator('a[href$="/responses/all/example.png"]').first.get_attribute("href")
            probe = visitor.context.new_page()
            assert image is not None
            response = probe.goto(image)
            assert response is not None
            assert response.status == 200 and response.body() == IMAGE_FIXTURE.read_bytes()
            assert require(probe.goto(link)).status == 404
            if folder:
                assert preview_link is not None
                assert require(probe.goto(preview_link)).status == 200
                expect(probe.locator(".header-url-text")).to_have_attribute("href", url)
            open_share()
            access = page.get_by_label("Access for leah")
            access.select_option("remove")
            dialog.locator("[data-share-save]").click()
            expect(access).to_have_count(0)
            assert require(visitor.reload()).status == 404
            assert require(probe.goto(image)).status == 404
            if folder:
                assert preview_link is not None
                assert require(probe.goto(preview_link)).status == 404
                assert folder_url is not None
                assert require(probe.goto(folder_url)).status == 404
                assert second is not None
                assert copied is not None
                assert require(second.goto(copied)).status == 404
        browser.close()
    assert not record.shared_with.exists()
    assert not snapshot.shared_with.exists()


@pytest.mark.django_db(transaction=True)
def test_folder_email_preview(admin_client, admin_user, mailpit):
    import shutil
    from email import policy
    from email.parser import BytesParser

    import requests
    from lxml.html import fromstring

    from archivebox.core.models import ArchiveResult, Folder, Snapshot
    from archivebox.crawls.models import Crawl
    from archivebox.tests.conftest import ADMIN_TEST_HOST, set_machine_config
    from archivebox.tests.test_snapshot_output_stacks import IMAGE_FIXTURE

    port, password, inbox = mailpit
    set_machine_config(
        EMAIL_HOST="127.0.0.1",
        EMAIL_PORT=port,
        EMAIL_HOST_USER="archivebox",
        EMAIL_HOST_PASSWORD=password,
        EMAIL_USE_TLS=False,
    )
    folder = Folder.objects.create(name="Museum collections", created_by=admin_user)
    crawl = Crawl.objects.create(urls="https://www.si.edu/", created_by=admin_user)
    snapshots = {}
    for title in ["Collections", "Museums", "Research", "Exhibitions", "Private"]:
        snapshot = Snapshot.objects.create(
            crawl=crawl,
            folder=folder,
            title=title,
            url=f"https://www.si.edu/{title.lower()}?source=never-include#private-fragment",
            config={"PERMISSIONS": "private" if title == "Private" else "public"},
        )
        snapshots[title] = snapshot
        if title == "Exhibitions":
            for plugin in ("screenshot", "favicon"):
                filename = f"{plugin}.png"
                path = snapshot.output_dir / plugin / filename
                path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(IMAGE_FIXTURE, path)
                ArchiveResult.objects.create(
                    snapshot=snapshot,
                    plugin=plugin,
                    status=ArchiveResult.StatusChoices.SUCCEEDED,
                    output_str=filename,
                    output_files={filename: {"size": path.stat().st_size, "mimetype": "image/png"}},
                    output_size=path.stat().st_size,
                )
    smart = Folder.objects.create(
        name="Smithsonian",
        created_by=admin_user,
        permissions="private",
        rules={"field": "url", "lookup": "icontains", "value": "si.edu"},
    )
    for item in (folder, smart):
        result = admin_client.post(
            f"/admin/core/folder/{item.pk}/set-permissions/",
            {"email": "jordan@example.org"},
            HTTP_HOST=ADMIN_TEST_HOST,
        )
        assert result.status_code == 200, result.content
        api = inbox + "/api/v1/"
        latest = requests.get(api + "messages").json()["messages"][0]
        message = requests.get(api + "message/" + latest["ID"]).json()
        html = fromstring(message["HTML"])
        for body in [html.text_content(), message["Text"]]:
            assert "4 snapshots" in body
            assert body.index("Exhibitions") < body.index("Research") < body.index("Museums")
            assert "si.edu" in body and "/exhibitions" not in body
            assert "https://www.si.edu/private" not in body and "https://www.si.edu/collections" not in body
        sources = html.xpath("//img/@src")
        assert "/exhibitions" not in message["HTML"]
        for body in [message["HTML"], message["Text"]]:
            assert "never-include" not in body and "private-fragment" not in body
        for title in ("Exhibitions", "Research", "Museums"):
            href = html.xpath("//a[normalize-space(.)=$title]/@href", title=title)[0]
            assert str(snapshots[title].pk) in href and href in message["Text"]
            assert "https://www.si.edu/" not in href
            if title == "Exhibitions":
                assert set(html.xpath("//a[img]/@href")) == {href}
        assert len(html.xpath('//a[normalize-space(.)="si.edu"]')) == 3
        assert len(html.xpath("//a//img")) == len(sources)
        assert len(set(html.xpath("//a/@href"))) == 4
        assert len(sources) == 2 and all(src.startswith("cid:") for src in sources)
        assert len(message["Inline"]) == 2
        # Mail clients can also display loose inline attachments below the card.
        raw = requests.get(api + "message/" + latest["ID"] + "/raw").content
        envelope = BytesParser(policy=policy.default).parsebytes(raw)
        assert envelope.get_content_type() == "multipart/alternative"
        plain, related = envelope.iter_parts()
        assert plain.get_content_type() == "text/plain" and related.get_content_type() == "multipart/related"
        body_html, *images = related.iter_parts()
        assert body_html.get_content_type() == "text/html"
        assert {part["Content-ID"] for part in images} == {f"<{src[4:]}>" for src in sources}
        assert all(part.get_content_disposition() == "inline" for part in images)
        assert html.xpath('//div[normalize-space(.)="…"]') and "…" in message["Text"].splitlines()

    # An untitled capture can have the complete source URL stored as its title.
    capture = snapshots["Exhibitions"]
    Snapshot.objects.filter(pk=capture.pk).update(title=capture.url)
    result = admin_client.post(
        f"/admin/core/snapshot/{capture.pk}/set-permissions/",
        {"email": "jordan@example.org"},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert result.status_code == 200, result.content
    latest = requests.get(api + "messages").json()["messages"][0]
    message = requests.get(api + "message/" + latest["ID"]).json()
    assert fromstring(message["HTML"]).xpath("//h1/a/text()") == ["si.edu"]
    assert len(message["Inline"]) == 1
    for body in [message["HTML"], message["Text"]]:
        assert "/exhibitions" not in body and "never-include" not in body and "private-fragment" not in body
