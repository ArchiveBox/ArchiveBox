# ci-runner: hosted
# Mailpit needs Docker, which is unavailable on the stock NAS runners.
"""Recover an admin account through the reset link delivered over SMTP."""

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
            expect(page.locator(".errornote")).to_contain_text("Please enter the correct username and password")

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
                page.get_by_role("link", name="Profile", exact=True).click()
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
                page.locator("#archivebox-setup-review").click()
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
