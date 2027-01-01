# ci-runner: hosted
# ci-workers: 1
# save_output starts an all-plugin capture once per pytest process.
"""Configured public aliases work without admitting unrelated public hosts."""

from archivebox.tests.conftest import set_machine_config
from archivebox.tests import require
import pytest

from archivebox.machine.models import Machine
from archivebox.tests.test_snapshot_output_stacks import save_output

pytestmark = pytest.mark.django_db


def configure_hosts(
    mode="safe-subdomains-fullreplay",
    allowed="demo.archivebox.localhost,archive.example.test",
    base_url="http://archivebox.localhost:5797",
):
    set_machine_config(BASE_URL=base_url, SERVER_SECURITY_MODE=mode, ALLOWED_HOSTS=allowed, PUBLIC_INDEX=True)


@pytest.mark.parametrize("host", ["demo.archivebox.localhost", "archive.example.test", "web.archivebox.localhost"])
@pytest.mark.parametrize("mode", ["safe-subdomains-fullreplay", "auto"])
def test_allowed_public_alias_serves_index(client, host, mode):
    configure_hosts(mode=mode)
    response = client.get("/public/", HTTP_HOST=f"{host}:5797")
    assert response.status_code == 200
    assert b"ArchiveBox" in response.content


@pytest.mark.parametrize("host", ["demo.archivebox.localhost", "archive.example.test", "web.archivebox.localhost"])
@pytest.mark.parametrize("mode", ["safe-subdomains-fullreplay", "auto"])
def test_public_homepage_reaches_index_in_one_redirect(client, host, mode):
    configure_hosts(mode=mode)
    response = client.get("/", HTTP_HOST=f"{host}:5797", follow=True)
    assert response.redirect_chain == [("/public/", 302)]
    assert response.status_code == 200
    assert response.resolver_match.url_name == "public-index"
    assert b"ArchiveBox" in response.content


def test_ipv6_public_alias_matches_only_the_configured_address(client):
    configure_hosts(mode="safe-onedomain-nojsreplay", allowed="[fd07::2]")
    assert client.get("/public/", HTTP_HOST="[fd07::2]:5797").status_code == 200
    assert client.get("/public/", HTTP_HOST="[fd07::3]:5797").status_code == 400


def test_authenticated_homepage_still_redirects_to_admin(client, admin_user):
    configure_hosts(mode="safe-onedomain-nojsreplay")
    client.force_login(admin_user)
    response = client.get("/", HTTP_HOST="archivebox.localhost:5797")
    assert response.status_code == 302
    assert response["Location"] == "/admin/core/snapshot/"


@pytest.mark.parametrize("config", [{"BASE_URL": ""}, {"PUBLIC_INDEX": False}])
def test_homepage_without_public_index_or_base_url_keeps_login_redirect(client, config):
    configure_hosts(mode="safe-onedomain-nojsreplay", allowed="archivebox.localhost")
    machine = Machine.current()
    machine.config = {**(machine.config or {}), **config}
    machine.save(update_fields=["config"])
    response = client.get("/", HTTP_HOST="archivebox.localhost:5797")
    assert response.status_code == 302
    assert response["Location"] == "/admin/login/?next=/"


@pytest.mark.parametrize("change", [{"SERVER_SECURITY_MODE": "unsafe-onedomain-noadmin"}, {"BASE_URL": "http://archivebox.localhost:5798"}])
def test_private_snapshot_grant_requires_current_control_plane(admin_client, admin_user, change):
    from urllib.parse import urlsplit
    from django.test import Client
    from archivebox.tests.test_member_permissions import capture

    configure_hosts(mode="safe-onedomain-nojsreplay", allowed="*")
    host = "archivebox.localhost:5797"
    snapshot = capture(admin_user, "https://henrygetz.github.io/PhotoBomb3D/")
    auth = admin_client.get("/admin/core/snapshot/auth/", {"snapshot": snapshot.pk}, HTTP_HOST=host)
    assert auth.status_code == 302
    grant = urlsplit(auth["Location"])
    assert grant.netloc == host
    handoff = grant.path + "?" + grant.query
    client = Client()
    granted = client.get(handoff, HTTP_HOST=host)
    assert granted.status_code == 302 and granted.cookies
    path = f"/snapshot/{snapshot.pk}/progress.json?snapshot_id={snapshot.pk}"
    assert client.get(path, HTTP_HOST=host).status_code == 200

    # A browser retains host cookies when a machine changes mode or port.
    set_machine_config(**change)
    denied = client.get(path, HTTP_HOST=host)
    assert denied.status_code == 302 and "/admin/core/snapshot/auth/" in denied["Location"]
    renewal = client.get(handoff, HTTP_HOST=host)
    assert renewal.status_code == 302 and "/admin/core/snapshot/auth/" in renewal["Location"]
    assert not renewal.cookies


def test_disabled_public_homepage_without_control_plane_remains_forbidden(client):
    configure_hosts(mode="unsafe-onedomain-noadmin")
    set_machine_config(PUBLIC_INDEX=False)
    response = client.get("/", HTTP_HOST="archivebox.localhost:5797")
    assert response.status_code == 403
    assert "Location" not in response


@pytest.mark.parametrize(
    "mode",
    ["safe-subdomains-fullreplay", "safe-onedomain-nojsreplay", "unsafe-onedomain-noadmin", "danger-onedomain-fullreplay", "auto"],
)
@pytest.mark.parametrize("host", ["unrelated.example.test", "archive.example.test.attacker.test"])
def test_unconfigured_public_host_is_rejected(client, mode, host):
    configure_hosts(mode=mode)
    response = client.get("/public/", HTTP_HOST=f"{host}:5797")
    assert response.status_code == 400
    assert "Location" not in response


@pytest.mark.parametrize("mode", ["safe-onedomain-nojsreplay", "unsafe-onedomain-noadmin", "danger-onedomain-fullreplay"])
@pytest.mark.parametrize("host", ["archivebox.localhost", "demo.archivebox.localhost", "archive.example.test"])
def test_single_domain_mode_serves_configured_public_hosts(client, mode, host):
    configure_hosts(mode=mode)
    response = client.get("/public/", HTTP_HOST=f"{host}:5797")
    assert response.status_code == 200


@pytest.mark.parametrize("allowed", ["*", "archive.example.test"])
@pytest.mark.parametrize("mode", ["safe-onedomain-nojsreplay", "safe-subdomains-fullreplay", "auto"])
def test_public_alias_cannot_log_in_or_write(client, admin_user, mode, allowed):
    from django.contrib.sessions.models import Session

    configure_hosts(mode=mode, allowed=allowed, base_url="http://archivebox.example.test:5797")
    host = "archive.example.test:5797"
    # Public admission must never grant permission to establish an admin
    # session. Use valid credentials so a rejected password cannot pass this test.
    sessions = Session.objects.count()
    response = client.post("/admin/login/", {"username": admin_user.username, "password": "testpassword"}, HTTP_HOST=host)
    assert response.status_code == 403
    assert "control plane disabled" in response.content.decode().lower()
    assert not response.cookies
    assert Session.objects.count() == sessions
    response = client.post("/admin/core/tag/add/", {"name": "public-alias", "created_by": admin_user.pk}, HTTP_HOST=host)
    assert response.status_code == 403
    assert "control plane disabled" in response.content.decode().lower()
    assert not response.cookies


@pytest.mark.parametrize("mode", ["safe-onedomain-nojsreplay", "auto"])
def test_public_alias_cannot_serve_single_domain_login(client, mode):
    configure_hosts(mode=mode, allowed="*", base_url="http://archivebox.example.test:5797")
    response = client.get("/admin/login/", HTTP_HOST="archive.example.test:5797")
    assert response.status_code == 403
    assert not response.cookies
    assert b'name="password"' not in response.content


@pytest.mark.parametrize(
    "base_url",
    ["http://archivebox.example.test:5797", "http://archive.example.test:5798", "https://archive.example.test:5797"],
)
def test_pinning_base_url_makes_previous_origin_read_only(client, admin_user, base_url):
    from django.conf import settings
    from django.urls import reverse
    from archivebox.core.models import Tag

    host = "archive.example.test:5797"
    configure_hosts(mode="safe-onedomain-nojsreplay", allowed="*", base_url="")
    response = client.post("/admin/login/", {"username": admin_user.username, "password": "testpassword"}, HTTP_HOST=host)
    assert response.status_code == 302
    assert response.cookies[settings.SESSION_COOKIE_NAME]["httponly"]
    assert not response.cookies[settings.SESSION_COOKIE_NAME]["domain"]
    path = reverse("admin:core_tag_add")
    assert client.post(path, {"name": "before-pin", "created_by": admin_user.pk}, HTTP_HOST=host).status_code == 302
    assert Tag.objects.filter(name="before-pin").exists()

    # The browser can still have a valid session on the original host.
    # Changing BASE_URL must take effect without a restart or a logout.
    configure_hosts(mode="safe-onedomain-nojsreplay", allowed="*", base_url=base_url)
    response = client.get("/", HTTP_HOST=host)
    assert response["Location"] == "/public/"
    assert not response.cookies
    response = client.post(path, {"name": "after-pin", "created_by": admin_user.pk}, HTTP_HOST=host)
    assert response.status_code == 403
    assert not response.cookies
    assert not Tag.objects.filter(name="after-pin").exists()


@pytest.mark.parametrize("mode", ["safe-subdomains-fullreplay", "auto"])
def test_builtin_role_and_original_domain_hosts_keep_existing_routing(snapshot, client, mode):
    configure_hosts(mode=mode)
    base = client.get("/public/?tag=example", HTTP_HOST="archivebox.localhost:5797")
    assert base.status_code == 302
    assert base["Location"] == "http://web.archivebox.localhost:5797/public/?tag=example"
    snapshot.permissions = "unlisted"
    snapshot.save(update_fields=["permissions"])
    output = save_output(snapshot, "singlefile")
    suffix = str(snapshot.id).replace("-", "")[-12:]
    snapshot_response = client.get(f"/singlefile/{output.output_str}", HTTP_HOST=f"snap-{suffix}.archivebox.localhost:5797")
    assert snapshot_response.status_code == 200
    body = b"".join(snapshot_response.streaming_content) if snapshot_response.streaming else snapshot_response.content
    assert b"Reading a tide table" in body
    assert client.get("/admin/login/", HTTP_HOST="admin.archivebox.localhost:5797").status_code == 200
    api = client.get("/", HTTP_HOST="api.archivebox.localhost:5797")
    assert api.status_code == 302
    assert api["Location"] == "/api/"
    assert client.get("/", HTTP_HOST="missing-original.archivebox.localhost:5797").status_code == 404


def test_trusted_preview_csp_includes_only_configured_public_origins(snapshot, client):
    configure_hosts()
    snapshot.permissions = "unlisted"
    snapshot.save(update_fields=["permissions"])
    output = save_output(snapshot, "singlefile")
    suffix = str(snapshot.id).replace("-", "")[-12:]
    response = client.get(
        f"/_card/{output.id}",
        HTTP_HOST=f"snap-{suffix}.archivebox.localhost:5797",
        HTTP_REFERER="http://attacker.example.test/",
    )
    assert response.status_code == 200
    ancestors = response["Content-Security-Policy"].split("frame-ancestors ")[1].split(";")[0].split()
    assert set(ancestors) == {
        "'self'",
        "http://archivebox.localhost:5797",
        "http://web.archivebox.localhost:5797",
        "http://admin.archivebox.localhost:5797",
        "http://demo.archivebox.localhost:5797",
        "http://archive.example.test:5797",
    }


@pytest.mark.parametrize(
    "allowed,host,status",
    [
        (".publisher.test", "alias.publisher.test", 200),
        (".publisher.test", "publisher.test", 200),
        (".publisher.test", "notpublisher.test", 400),
        ("*", "arbitrary.test", 200),
    ],
)
def test_standard_django_allowed_host_patterns(client, allowed, host, status):
    configure_hosts(mode="safe-onedomain-nojsreplay", allowed=allowed)
    assert client.get("/public/", HTTP_HOST=host).status_code == status


def test_wildcard_admission_does_not_allow_arbitrary_frame_ancestors(snapshot, client):
    configure_hosts(allowed="*")
    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    output = save_output(snapshot, "singlefile")
    suffix = str(snapshot.id).replace("-", "")[-12:]
    response = client.get(f"/_card/{output.id}", HTTP_HOST=f"snap-{suffix}.archivebox.localhost:5797")
    ancestors = response["Content-Security-Policy"].split("frame-ancestors ")[1].split(";")[0].split()
    assert set(ancestors) == {
        "'self'",
        "http://archivebox.localhost:5797",
        "http://web.archivebox.localhost:5797",
        "http://admin.archivebox.localhost:5797",
    }


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("mode", ["safe-subdomains-fullreplay", "safe-onedomain-nojsreplay"])
def test_public_alias_previews_render_in_real_browser(snapshot, admin_user, live_server, browser_runtime, tmp_path, mode):
    from urllib.parse import urlsplit
    from django.conf import settings
    from playwright.sync_api import sync_playwright

    port = urlsplit(live_server.url).port
    configure_hosts(mode=mode, allowed="demo.archivebox.localhost,publisher.localhost", base_url=f"http://archivebox.localhost:{port}")
    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    save_output(snapshot, "singlefile")
    import shutil
    from pathlib import Path
    from archivebox.core.models import ArchiveResult
    from archivebox.tests.conftest import REPO_ROOT

    image = Path(snapshot.output_dir) / "screenshot/screenshot.png"
    image.parent.mkdir(parents=True)
    shutil.copyfile(REPO_ROOT / "publicsite/assets/social-card.png", image)
    output = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="screenshot",
        status="succeeded",
        output_str=image.name,
        output_files={image.name: {"size": image.stat().st_size, "mimetype": "image/png"}},
        output_size=image.stat().st_size,
    )
    snapshot.status = "sealed"
    snapshot.save(update_fields=["status"])
    errors = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page()
        page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
        auth_names = {settings.SESSION_COOKIE_NAME, settings.CSRF_COOKIE_NAME}
        for alias in ("demo.archivebox.localhost", "publisher.localhost"):
            response = page.goto(f"http://{alias}:{port}/public/")
            assert response is not None
            assert response.status == 200
            assert urlsplit(page.url).hostname == alias
            card = page.locator(f'iframe[src*="/_card/{output.id}"]')
            card.scroll_into_view_if_needed()
            card_frame = card.element_handle().content_frame()
            assert card_frame is not None
            card_frame.locator("img").wait_for()
            card_frame.wait_for_function("Array.from(document.images).some(image => image.complete && image.naturalWidth > 0)")
            response = page.goto(f"http://{alias}:{port}{snapshot.get_absolute_url()}/index.html")
            assert response is not None
            assert response.status == 200
            main = page.frame_locator("#main-frame")
            if mode == "safe-subdomains-fullreplay":
                main = main.frame_locator("#document")
            main.get_by_text("Reading a tide table", exact=False).wait_for()
            assert main.get_by_text("Reading a tide table", exact=False).is_visible()
            assert auth_names.isdisjoint(require(cookie.get("name")) for cookie in page.context.cookies(f"http://{alias}:{port}/"))
            page.screenshot(path=str(tmp_path / f"{mode}-{alias}.png"))
        assert not any("frame-ancestors" in message for message in errors), errors
        admin_host = "admin.archivebox.localhost" if mode == "safe-subdomains-fullreplay" else "archivebox.localhost"
        origin = f"http://{admin_host}:{port}"
        page.goto(f"{origin}/admin/login/?next=/admin/")
        page.locator('input[name="username"]').fill(admin_user.username)
        page.locator('input[name="password"]').fill("testpassword")
        page.locator('button[type="submit"], input[type="submit"]').click()
        page.wait_for_url(f"{origin}/admin/")
        cookies = {require(cookie.get("name")): cookie for cookie in page.context.cookies(origin)}
        assert auth_names <= cookies.keys()
        assert require(cookies[settings.SESSION_COOKIE_NAME].get("httpOnly"))
        assert all(require(cookies[name].get("domain")) == admin_host for name in auth_names)
        # The subdomain login hint intentionally redirects /public/ to
        # admin after sign-in. Revisit the snapshot itself in this session.
        for alias in ("demo.archivebox.localhost", "publisher.localhost"):
            response = page.goto(f"http://{alias}:{port}{snapshot.get_absolute_url()}/index.html")
            assert response is not None
            assert response.status == 200
            assert urlsplit(page.url).hostname == alias
            assert auth_names.isdisjoint(require(cookie.get("name")) for cookie in page.context.cookies(f"http://{alias}:{port}/"))
        if mode == "safe-subdomains-fullreplay":
            suffix = str(snapshot.id).replace("-", "")[-12:]
            for host in ("web.archivebox.localhost", "demo.archivebox.localhost", f"snap-{suffix}.archivebox.localhost"):
                cookies = page.context.cookies([f"http://{host}:{port}/"])
                # The existing GMT_OFFSET preference is not authentication.
                assert {
                    require(cookie.get("name")): require(cookie.get("value"))
                    for cookie in cookies
                    if require(cookie.get("name")) != "GMT_OFFSET"
                } == {
                    "archivebox_admin_logged_in": "1",
                }
            assert {require(cookie.get("name")) for cookie in page.context.cookies([f"http://publisher.localhost:{port}/"])} <= {
                "GMT_OFFSET",
            }
        browser.close()


@pytest.mark.parametrize("mode", ["safe-onedomain-nojsreplay", "auto"])
def test_single_domain_saved_html_keeps_source_and_viewer_separate(snapshot, client, mode):
    from urllib.parse import urlsplit

    from archivebox.core.routes_util import build_snapshot_url
    from archivebox.plugins.discovery import get_plugin_catalog, get_snapshot_role_names

    configure_hosts(mode=mode, base_url="http://archivebox.example.test:5797")
    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    # Exercise new providers as they ship. The snapshot security policy must also cover
    # arbitrary helper files and old collections without result manifests.
    providers = set(get_snapshot_role_names("html"))
    providers.update(p.name for p in get_plugin_catalog().values() if "text/html" in p.manifest.get("output_mimetypes", ()))
    assert {"singlefile", "readability", "dom", "wget", "defuddle", "mercury", "trafilatura"} <= providers
    paths = []
    for plugin in sorted(providers):
        result = save_output(snapshot, plugin, extra_files=("other.html",))
        paths.extend([f"{plugin}/{result.output_str}", f"{plugin}/other.html"])
    original = (snapshot.output_dir / paths[0]).read_bytes()
    (snapshot.output_dir / "unlisted.html").write_bytes(original)
    for path in [*paths, "unlisted.html"]:
        target = urlsplit(build_snapshot_url(str(snapshot.id), path))
        raw = client.get(target.path + "?raw=1", HTTP_HOST=target.netloc)
        assert raw.status_code == 200, path
        assert raw["Content-Type"].split(";")[0] == "text/plain", path
        assert raw["X-Content-Type-Options"] == "nosniff"
        assert b"".join(raw.streaming_content) == original
        partial = client.get(target.path, HTTP_HOST=target.netloc, HTTP_RANGE="bytes=0-31")
        assert partial.status_code == 206, path
        assert partial["Content-Type"].split(";")[0] == "text/plain"
        assert "Range" in partial["Vary"]
        assert "script-src 'none'" in partial["Content-Security-Policy"]
        assert b"".join(partial.streaming_content) == original[:32]
        # Use the same document URL for both navigations. Installed full
        # viewers have a separate URL and load saved HTML in a nested frame.
        frame = client.get(target.path, HTTP_HOST=target.netloc, HTTP_SEC_FETCH_DEST="iframe")
        assert frame.status_code == 200, path
        assert "sandbox;" in frame["Content-Security-Policy"]
        # Resource URLs are scoped to this snapshot, even when snapshot,
        # the index and the control plane share a host.
        root = build_snapshot_url(str(snapshot.id)).rstrip("/") + "/"
        directives = {d.split()[0]: d.split()[1:] for d in frame["Content-Security-Policy"].split(";") if d.strip()}
        assert directives["default-src"] == ["'none'"]
        assert directives["frame-src"] == [root]
        for kind in ("style-src", "img-src", "media-src", "font-src"):
            assert root in directives[kind]
            assert "'self'" not in directives[kind]
        assert "script-src 'none'" in frame["Content-Security-Policy"]
        assert b"<h1>Reading a tide table</h1>" in frame.content, path
        assert "Sec-Fetch-Dest" in frame["Vary"]
        direct = client.get(target.path, HTTP_HOST=target.netloc, HTTP_SEC_FETCH_DEST="document")
        assert direct.status_code == 200, path
        assert "Sec-Fetch-Dest" in direct["Vary"]
        assert "script-src 'none'" in direct["Content-Security-Policy"]
        assert "sandbox;" in direct["Content-Security-Policy"]
        assert b"&lt;h1&gt;Reading a tide table&lt;/h1&gt;" in direct.content, path
        assert b"<h1>Reading a tide table</h1>" not in direct.content
        assert b"<script>\n        console.log" not in direct.content


def test_single_domain_installed_card_and_full_scripts(snapshot, client):
    import re
    from urllib.parse import urlsplit

    from lxml.html import fromstring
    from archivebox.core.routes_util import build_snapshot_url
    from archivebox.plugins.discovery import (
        get_previewers,
        get_file_previewer,
        get_plugin_catalog,
        get_plugin_template,
        plugin_has_custom_full_response,
    )

    configure_hosts(mode="safe-onedomain-nojsreplay")
    snapshot.permissions = "public"
    snapshot.title = 'Title & "caption" <metadata-marker>'
    snapshot.save(update_fields=["permissions", "title"])
    seen = set()
    for plugin in sorted(get_plugin_catalog()):
        slots = [slot for slot in ("card", "full") if get_plugin_template(plugin, slot, fallback=False)]
        if get_file_previewer(f"{plugin}/content.html"):
            slots.append("previewer")
        if not slots:
            continue
        result = save_output(snapshot, plugin, filename='Notes & "draft" <filename-marker>.html')
        for slot in slots:
            # Custom format handlers generate their own documents, covered
            # by the browser tests for the installed player and its worker.
            if slot == "full" and plugin_has_custom_full_response(plugin):
                continue
            path = f"_card/{result.pk}" if slot == "card" else f"{plugin}/{result.output_str}"
            target = urlsplit(build_snapshot_url(str(snapshot.id), path))
            response = client.get(target.path + ("?preview=1" if slot != "card" else ""), HTTP_HOST=target.netloc)
            assert response.status_code == 200, (plugin, slot)
            document = fromstring(response.content.decode())
            assert not document.xpath("//metadata-marker|//filename-marker"), (plugin, slot)
            policy = response["Content-Security-Policy"]
            directives = {v.split()[0]: v.split()[1:] for d in policy.split(";") if (v := d.strip())}
            for directive in ("script-src", "script-src-attr", "script-src-elem"):
                assert "'unsafe-inline'" not in directives.get(directive, []), (plugin, slot)
                assert "'unsafe-eval'" not in directives.get(directive, []), (plugin, slot)
            for script in document.xpath('//script[not(@type) or @type="module" or @type="text/javascript"]'):
                nonce = script.get("nonce", "")
                assert re.fullmatch(r"[a-zA-Z0-9_-]{22,}", nonce), (plugin, slot)
                assert f"'nonce-{nonce}'" in directives["script-src"], (plugin, slot)
            seen.add((plugin, slot))
    assert {(name, "full") for name in ("git", "seo", "ytdlp", "telegram")} <= seen
    assert ("readability", "previewer" if get_file_previewer("readability/content.html") else "full") in seen

    # A standalone previewer can be selected by file extension even when a
    # different plugin saved the file. Its scripts must be installed assets.
    extensions = [
        (ext, owner) for owner, slot, patterns in get_previewers().values() if slot == "" for ext in patterns if ext.startswith(".")
    ]
    assert (".glb", "caddl") in extensions
    for extension, provider in extensions:
        name = f'Notes & "draft" <filename-marker>{extension}'
        (snapshot.output_dir / name).write_bytes(b"")
        target = urlsplit(build_snapshot_url(str(snapshot.id), name))
        response = client.get(target.path + "?preview=1", HTTP_HOST=target.netloc)
        assert response.status_code == 200, (provider, extension)
        document = fromstring(response.content.decode())
        assert not document.xpath("//filename-marker")
        assert document.xpath("//script/@src"), (provider, extension)
        scripts = next(d.strip() for d in response["Content-Security-Policy"].split(";") if d.strip().startswith("script-src "))
        assert scripts == "script-src 'self'", (provider, extension)


def test_pdf_delivery_follows_snapshot_mode(snapshot, client, browser_runtime):
    from pathlib import Path
    from urllib.parse import urlsplit
    from playwright.sync_api import sync_playwright
    from archivebox.core.routes_util import build_snapshot_url

    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    output = snapshot.output_dir / "pdf" / "output.pdf"
    output.parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]))
        page = browser.new_page()
        page.goto((Path(__file__).parent / "fixtures/crontab-resources/page.html").as_uri())
        source = page.pdf()
        browser.close()
    output.write_bytes(source)
    for mode in ("safe-subdomains-fullreplay", "safe-onedomain-nojsreplay", "auto"):
        configure_hosts(mode=mode, base_url="http://archivebox.example.test:5797")
        target = urlsplit(build_snapshot_url(str(snapshot.pk), "pdf/output.pdf"))
        for method, headers in ((client.head, {}), (client.get, {}), (client.get, {"HTTP_RANGE": "bytes=0-63"})):
            response = method(target.path, HTTP_HOST=target.netloc, **headers)
            assert response.status_code == (206 if headers else 200)
            assert response["Content-Type"] == "application/pdf"
            if mode == "safe-subdomains-fullreplay":
                assert not response.get("Content-Disposition", "").startswith("attachment")
            else:
                assert response["Content-Disposition"] == 'attachment; filename="output.pdf"'
                assert "sandbox;" in response["Content-Security-Policy"]
            if method == client.get:
                assert b"".join(response.streaming_content) == (source[:64] if headers else source)
        if mode != "safe-subdomains-fullreplay":
            preview = client.get(target.path, HTTP_HOST=target.netloc, HTTP_SEC_FETCH_DEST="iframe")
            assert preview["Content-Type"].startswith("text/html")
            assert b"Download PDF" in preview.content
            assert "sandbox allow-downloads allow-same-origin; default-src 'none'" in preview["Content-Security-Policy"]
            assert "Sec-Fetch-Dest" in preview["Vary"]


def test_saved_document_policy_ignores_manifest_mime_and_parse_errors(snapshot, client):
    from urllib.parse import urlsplit

    from archivebox.core.routes_util import build_snapshot_url

    configure_hosts(mode="safe-onedomain-nojsreplay")
    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    # Interrupted captures may contain a fragment and stale MIME metadata.
    # The policy must apply before any parsing or content detection.
    names = [f'Notes & "draft" <v2>.{ext}' for ext in ("HTML", "htm", "xhtml", "svg", "xml", "mhtml", "data", "unknown")]
    result = save_output(snapshot, "staticfile", filename=names[0], extra_files=names[1:])
    fragment = b"<p>Unfinished paragraph"
    result.output_files = {name: {"size": len(fragment), "mimetype": "text/plain"} for name in names}
    result.save(update_fields=["output_files"])
    for name in names:
        (snapshot.output_dir / result.plugin / name).write_bytes(fragment)
        target = urlsplit(build_snapshot_url(str(snapshot.id), f"{result.plugin}/{name}"))
        for method in (client.head, client.get):
            response = method(target.path + "?raw=1", HTTP_HOST=target.netloc)
            assert response.status_code == 200
            assert response["X-Content-Type-Options"] == "nosniff"
            assert "sandbox;" in response["Content-Security-Policy"]
            assert "script-src 'none'" in response["Content-Security-Policy"]
            if method == client.get:
                assert b"".join(response.streaming_content) == fragment


@pytest.mark.parametrize("mode", ["safe-onedomain-nojsreplay", "auto", "safe-subdomains-fullreplay"])
def test_saved_script_mime_tracks_snapshot_mode(snapshot, client, mode):
    from pathlib import Path
    from urllib.parse import urlsplit
    from archivebox.core.routes_util import build_snapshot_url

    configure_hosts(mode=mode, base_url="http://archivebox.example.test:5797")
    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    source = (Path(__file__).parent / "fixtures/crontab-resources/index.js").read_bytes()
    snapshot.output_dir.mkdir(parents=True, exist_ok=True)
    for name in ("index.js", "index.mjs"):
        (snapshot.output_dir / name).write_bytes(source)
        target = urlsplit(build_snapshot_url(str(snapshot.id), name))
        for query in ("", "?raw=1"):
            response = client.get(target.path + query, HTTP_HOST=target.netloc, HTTP_SEC_FETCH_DEST="script")
            assert response.status_code == 200
            assert response["X-Content-Type-Options"] == "nosniff"
            mime = response["Content-Type"].split(";")[0]
            if mode == "safe-subdomains-fullreplay":
                assert mime in {"text/javascript", "application/javascript"}
            else:
                assert mime == "text/plain"
            assert b"".join(response.streaming_content) == source


@pytest.mark.django_db(transaction=True)
def test_single_domain_article_uses_reader_with_multiple_outputs(snapshot, live_server, browser_runtime):
    from base64 import b64encode
    from hashlib import sha256
    from django.template.loader import render_to_string
    from urllib.parse import urlsplit
    from playwright.sync_api import expect, sync_playwright

    port = urlsplit(live_server.url).port
    origin = f"http://archivebox.localhost:{port}"
    configure_hosts(mode="safe-onedomain-nojsreplay", base_url=origin)
    snapshot.permissions = "public"
    snapshot.status = "sealed"
    snapshot.save(update_fields=["permissions", "status"])
    for plugin in ("readability", "defuddle", "dom", "wget"):
        save_output(snapshot, plugin)
    # The file browser owns the preview controls. The saved article inside
    # its reader must remain visible even with scripts disabled.
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page()
        messages = []
        page.on("console", lambda message: messages.append(message.text))
        responses = []
        page.on("response", responses.append)
        page.goto(f"{origin}{snapshot.get_absolute_url()}/index.html#readability")
        viewer = page.frame_locator("#main-frame")
        preview = viewer.frame_locator('iframe[name="file-preview"]')
        expect(preview.locator("#reader")).to_be_visible()
        reader = preview.frame_locator("#reader")
        expect(reader.get_by_text("Reading a tide table", exact=True)).to_be_visible()
        # Only the installed height observer runs in this opaque frame. The
        # article must restore the script ban before parsing the saved HTML.
        frame = preview.locator("#reader")
        expect(frame).to_have_attribute("sandbox", "allow-scripts")
        assert frame.evaluate("node => node.contentDocument === null")
        src = frame.evaluate("node => node.src")
        response = next(item for item in responses if item.url == src and item.request.is_navigation_request())
        policy = require(response.header_value("content-security-policy"))
        digest = b64encode(sha256(render_to_string("static/preview_height.js.html").encode()).digest()).decode()
        assert f"script-src-elem 'sha256-{digest}';" in policy
        assert "script-src 'none';" in policy
        body = response.body()
        assert body.index(b"script-src 'none'; script-src-elem 'none'") < body.index(b"<h1>Reading a tide table</h1>")
        for plugin in ("dom", "wget"):
            page.goto(f"{origin}{snapshot.get_absolute_url()}/index.html#{plugin}")
            expect(viewer.locator("h1")).to_have_text("Reading a tide table")
            direct = browser.new_page()
            direct.goto(page.locator("#main-frame").evaluate("frame => frame.src"))
            expect(direct.locator("body")).to_contain_text("<h1>Reading a tide table</h1>")
            direct.close()
        assert "tide-table-loaded" not in messages
        browser.close()


def test_missing_base_url_never_derives_allowed_roles_from_untrusted_host(client):
    configure_hosts(allowed="archive.example.test")
    set_machine_config(BASE_URL="")
    for host in ("admin.attacker.test", "api.attacker.test", "snap-123456789abc.attacker.test"):
        assert client.get("/public/", HTTP_HOST=host).status_code == 400


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("mode", ["safe-subdomains-fullreplay", "safe-onedomain-nojsreplay"])
def test_explicit_startup_allowlist_admits_base_url_without_wildcard(tmp_path, mode):
    from archivebox.tests.conftest import init_archive, run_python_cwd

    init_archive(tmp_path)
    script = f"""
import os
os.environ.update(BASE_URL="http://canonical.example.test:5797", ALLOWED_HOSTS="alias.example.test", SERVER_SECURITY_MODE={mode!r})
import django
django.setup()
from django.test import Client
from django.conf import settings
client = Client()
for host in ("canonical.example.test", "alias.example.test"):
    response = client.get("/public/", HTTP_HOST=host + ":5797")
    if {mode!r} == "safe-subdomains-fullreplay" and host == "canonical.example.test":
        assert response.status_code == 302, (host, response.status_code)
        assert response["Location"] == "http://web.canonical.example.test:5797/public/"
        assert client.get("/public/", HTTP_HOST="web.canonical.example.test:5797").status_code == 200
    else:
        assert response.status_code == 200, (host, response.status_code)
assert client.get("/public/", HTTP_HOST="other.example.test:5797").status_code == 400
assert "canonical.example.test" in settings.ALLOWED_HOSTS
if {mode!r} == "safe-onedomain-nojsreplay":
    assert "*" not in settings.ALLOWED_HOSTS
print("startup host policy passed")
"""
    stdout, stderr, code = run_python_cwd(script, tmp_path)
    assert code == 0, stdout + stderr
    assert "startup host policy passed" in stdout


@pytest.mark.parametrize("mode", ["safe-onedomain-nojsreplay", "auto"])
def test_multiple_base_urls_require_exact_origins(client, admin_user, mode):
    from django.conf import settings

    configure_hosts(mode=mode, allowed="*", base_url="https://localhost:15971, http://127.0.0.1:15871")
    for host, secure in (("localhost:15971", True), ("127.0.0.1:15871", False)):
        client.cookies.clear()
        response = client.post(
            "/admin/login/",
            {"username": admin_user.username, "password": "testpassword"},
            HTTP_HOST=host,
            secure=secure,
        )
        assert response.status_code == 302
        session = response.cookies[settings.SESSION_COOKIE_NAME]
        assert not session["domain"] and bool(session["secure"]) == secure
        assert bool(response.cookies[settings.CSRF_COOKIE_NAME]["secure"]) == secure

    # A wildcard public allowlist must not authorize a different port, scheme
    # or hostname even if the browser already has a session for that host.
    for host, secure in (("127.0.0.1:15971", False), ("localhost:15971", False), ("[::1]:15871", False)):
        response = client.get("/admin/", HTTP_HOST=host, secure=secure)
        assert response.status_code == 403
        assert not response.cookies
