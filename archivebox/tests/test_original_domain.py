"""Native serving files by original domain using unchanged real Hacker News captures."""

from archivebox.tests import streaming_content
import gzip
import hashlib
import json
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from django.test import Client

from archivebox.tests.conftest import ADMIN_TEST_HOST, set_machine_config

pytestmark = pytest.mark.django_db(transaction=True)
DOMAIN_HOST = "news.ycombinator.com.archivebox.localhost:5797"


@pytest.fixture
def saved_site(crawl):
    from archivebox.core.models import ArchiveResult, Snapshot

    set_machine_config(BASE_URL="http://archivebox.localhost:5797", SERVER_SECURITY_MODE="safe-subdomains-fullreplay")

    fixture = Path(__file__).parent / "fixtures/original-domain"
    snapshots = []
    for record in json.loads((fixture / "captures.json").read_text()):
        body = gzip.decompress((fixture / record["file"]).read_bytes())
        assert hashlib.sha256(body).hexdigest() == record["sha256"]
        snapshot = Snapshot.objects.create(url=record["url"], crawl=crawl, config={"PERMISSIONS": "public"}, output_size=len(body))
        output = snapshot.output_dir / "dom/output.html"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(body)
        ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin="dom",
            hook_name="on_Snapshot__53_dom.js",
            status="succeeded",
            output_str="dom/output.html",
            output_files={"dom/output.html": {"size": len(body), "mimetype": "text/html"}},
            output_size=len(body),
        )
        snapshots.append((snapshot, output, body))
    return snapshots


def test_original_domain_links_select_saved_pages_and_preserve_capture_bytes(client, saved_site):
    response = client.get("/", HTTP_HOST=DOMAIN_HOST)
    assert response.status_code == 200
    assert f'href="http://{DOMAIN_HOST}/newest"'.encode() in response.content
    assert b'href="https://news.ycombinator.com/ask"' in response.content
    assert b"data-archivebox-original-domain" in response.content
    newest = client.get("/newest", HTTP_HOST=DOMAIN_HOST)
    assert newest.status_code == 200
    assert b"New Links" in newest.content
    query_page = client.get("/from?site=gatezh.com", HTTP_HOST=DOMAIN_HOST)
    assert query_page.status_code == 200

    class Links(HTMLParser):
        def handle_starttag(self, tag, attrs):
            if tag == "a" and (href := dict(attrs).get("href")):
                links.append(urlsplit(href))

    links = []
    Links().feed(query_page.content.decode())
    assert any(link.hostname == "gatezh.com" and link.path == "/posts/macos-secure-enclave-ssh-keys/" for link in links)
    assert any(link.netloc == DOMAIN_HOST and link.path == "/from" and parse_qs(link.query) == {"site": ["gatezh.com"]} for link in links)
    assert client.get("/from?site=not-captured.example", HTTP_HOST=DOMAIN_HOST).status_code == 404
    assert client.get("/newest?different=1", HTTP_HOST=DOMAIN_HOST).status_code == 404
    for snapshot, output, body in saved_site:
        raw = client.get(f"/_archivebox/files/{snapshot.id}/dom/output.html?raw=1", HTTP_HOST=DOMAIN_HOST)
        served = b"".join(raw.streaming_content) if raw.streaming else raw.content
        assert raw.status_code == 200 and served == body
        assert output.read_bytes() == body


@pytest.mark.parametrize(
    "permissions,mode,isolated",
    [
        ("public", "safe-subdomains-fullreplay", True),
        ("private", "safe-subdomains-fullreplay", False),
        ("unlisted", "safe-subdomains-fullreplay", False),
        ("public", "safe-onedomain-nojsreplay", False),
    ],
)
def test_domains_name_browses_saved_site_and_count_lists_snapshots(admin_client, saved_site, permissions, mode, isolated):
    from archivebox.core.routes_util import build_snapshot_detail_url

    set_machine_config(SERVER_SECURITY_MODE=mode)
    root = saved_site[0][0]
    root.config = {**root.config, "PERMISSIONS": permissions}
    root.save(update_fields=["config"])
    admin_host = "archivebox.localhost:5797" if mode == "safe-onedomain-nojsreplay" else ADMIN_TEST_HOST
    response = admin_client.get("/admin/domains/", {"table": "1"}, HTTP_HOST=admin_host)
    assert response.status_code == 200
    row = next(row for row in response.context["domains"] if row["domain"] == "ycombinator.com")
    assert row["root_id"] == root.pk
    assert row["snapshot_url"] == "/admin/core/snapshot/?domain=%2A.ycombinator.com"
    if isolated:
        assert row["domain_url"] == f"http://{DOMAIN_HOST}/"
        snapshot_response = Client().get("/", HTTP_HOST=DOMAIN_HOST)
        assert snapshot_response.status_code == 200
        assert f'href="http://{DOMAIN_HOST}/newest"'.encode() in snapshot_response.content
        assert Client().get("/newest", HTTP_HOST=DOMAIN_HOST).status_code == 200
    else:
        assert (
            row["domain_url"] == build_snapshot_detail_url(root.archive_path_from_db, request=response.wsgi_request) + "?header=collapsed"
        )


def test_private_domain_snapshot_grant_is_host_scoped_and_revoked_by_logout(admin_client, saved_site):
    for snapshot, _output, _body in saved_site:
        snapshot.config = {**snapshot.config, "PERMISSIONS": "private"}
        snapshot.save(update_fields=["config"])
    assert Client().get("/", HTTP_HOST=DOMAIN_HOST).status_code == 404
    first = saved_site[0][0]
    assert (
        admin_client.get(
            "/admin/core/snapshot/auth/",
            {
                "snapshot": str(first.id),
                "original_domain": "unrelated.example",
                "next": "/",
            },
            HTTP_HOST=ADMIN_TEST_HOST,
        ).status_code
        == 404
    )
    auth = admin_client.get(
        "/admin/core/snapshot/auth/",
        {
            "snapshot": str(first.id),
            "original_domain": "news.ycombinator.com",
            "next": "/newest",
        },
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert auth.status_code == 302
    grant = urlsplit(auth["Location"])
    assert grant.hostname == "news.ycombinator.com.archivebox.localhost"
    snapshot_client = Client()
    granted = snapshot_client.get(grant.path + "?" + grant.query, HTTP_HOST=DOMAIN_HOST)
    assert granted.status_code == 302 and granted["Location"] == "/newest"
    assert all(not cookie["domain"] and cookie["httponly"] for cookie in granted.cookies.values())
    assert snapshot_client.get("/newest", HTTP_HOST=DOMAIN_HOST).status_code == 200
    raw_url = f"/_archivebox/files/{first.id}/dom/output.html?raw=1"
    assert snapshot_client.get(raw_url, HTTP_HOST=DOMAIN_HOST).status_code == 200
    assert snapshot_client.get(raw_url, HTTP_HOST="other.example.archivebox.localhost:5797").status_code == 404
    assert snapshot_client.get("/", HTTP_HOST="other.example.archivebox.localhost:5797").status_code == 404
    admin_client.logout()
    assert snapshot_client.get("/newest", HTTP_HOST=DOMAIN_HOST).status_code == 404
    assert snapshot_client.get(raw_url, HTTP_HOST=DOMAIN_HOST).status_code == 404


@pytest.mark.parametrize("rewrite_all", [False, True])
def test_original_domain_browser_navigation(saved_site, live_server, browser_runtime, tmp_path, rewrite_all):
    from playwright.sync_api import sync_playwright

    # The saved HTML still contains relative styles/scripts/images. Capture their
    # actual bytes too, so clicking a saved page never waits on the live HN origin.
    assets = Path(__file__).parent / "fixtures/original-domain/assets"
    for record in json.loads((assets / "captures.json").read_text()):
        body = gzip.decompress((assets / record["file"]).read_bytes())
        assert hashlib.sha256(body).hexdigest() == record["sha256"]
        name = Path(urlsplit(record["url"]).path).name
        for _snapshot, output, _html in saved_site:
            output.with_name(name).write_bytes(body)

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}", REWRITE_ARCHIVED_LINKS=rewrite_all)
    from archivebox.core.routes_util import build_snapshot_url

    origin = f"http://news.ycombinator.com.archivebox.localhost:{port}"
    start = build_snapshot_url(str(saved_site[0][0].id), "dom/output.html") if rewrite_all else origin + "/"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=[
                *browser_runtime["chrome_args"],
                "--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1",
            ],
        )
        page = browser.new_page()
        requests = []
        responses = []
        page.on("request", lambda request: requests.append(urlsplit(request.url)))
        page.on("response", lambda response: responses.append((urlsplit(response.url), response.status)))
        response = page.goto(start, wait_until="domcontentloaded")
        assert response is not None
        assert response.status == 200
        page.get_by_role("link", name="new", exact=True).click()
        page.wait_for_url(origin + "/newest")
        assert "New Links" in page.title()
        page.screenshot(path=str(tmp_path / "original-domain-hn-newest.png"), full_page=True)
        external = [
            request.geturl()
            for request in requests
            if request.scheme in {"http", "https"} and not request.netloc.endswith(f".archivebox.localhost:{port}")
        ]
        assert not external
        assert any(
            response.netloc == urlsplit(origin).netloc and response.path.endswith("/news.css") and status == 200
            for response, status in responses
        )
        browser.close()
    assert all(output.read_bytes() == body for _snapshot, output, body in saved_site)


def test_snapshot_link_setting_hides_nondiscoverable_targets(client, saved_site):
    from archivebox.core.routes_util import build_snapshot_url

    snapshot, output, body = saved_site[0]
    snapshot_location = urlsplit(build_snapshot_url(str(snapshot.id), "dom/output.html"))
    before = client.get(snapshot_location.path, HTTP_HOST=snapshot_location.netloc)
    assert before.status_code == 200
    before_body = b"".join(before.streaming_content) if before.streaming else before.content
    assert b"data-archivebox-original-domain" not in before_body
    set_machine_config(REWRITE_ARCHIVED_LINKS=True)
    enabled = client.get(snapshot_location.path, HTTP_HOST=snapshot_location.netloc)
    assert enabled.status_code == 200
    assert f'href="http://{DOMAIN_HOST}/newest"'.encode() in enabled.content
    assert b'href="https://news.ycombinator.com/ask"' in enabled.content
    for permission in ("private", "unlisted"):
        other = saved_site[1][0]
        other.config = {**other.config, "PERMISSIONS": permission}
        other.save(update_fields=["config"])
        restricted = client.get(snapshot_location.path, HTTP_HOST=snapshot_location.netloc)
        assert restricted.status_code == 200
        assert f"http://{DOMAIN_HOST}/newest".encode() not in restricted.content
        assert b'href="https://news.ycombinator.com/newest"' in restricted.content
    assert output.read_bytes() == body


def test_navigation_preserves_doctype_without_explicit_head():
    from archivebox.misc.serve_static import rewrite_navigation_links

    body = (Path(__file__).parent / "fixtures/crontab-resources/page.html").read_text()
    body = body.replace("<head>", "").replace("</head>", "")
    rewritten, _ = rewrite_navigation_links(body, "https://crontab.guru/", {}, asset_base="https://archive.example/files/")
    assert rewritten.lstrip().lower().startswith("<!doctype html>")
    assert '<base href="https://archive.example/files/">' in rewritten


def test_navigation_leaves_saved_lazy_background_markup_unchanged():
    from archivebox.misc.serve_static import rewrite_navigation_links

    body = (Path(__file__).parent / "fixtures/bablosoft-lazy-image/background.html").read_text()
    rewritten, _ = rewrite_navigation_links(body, "https://bablosoft.com/", {})
    assert rewritten.endswith(body)


def test_original_domain_resources_preserve_query_and_fragment(client, saved_site):
    import shutil

    snapshot, output, body = saved_site[0]
    asset = output.parent / "captured-image.png"
    shutil.copyfile(Path(__file__).parent / "fixtures/redirected-image/image.png", asset)
    source = body.replace(b"</body>", b'<img src="captured-image.png?revision=2#preview"></body>')
    output.write_bytes(source)
    response = client.get("/", HTTP_HOST=DOMAIN_HOST)
    assert response.status_code == 200
    target = f"/_archivebox/files/{snapshot.id}/dom/captured-image.png?revision=2#preview"
    assert target.encode() in response.content
    assert output.read_bytes() == source


def test_public_navigation_map_only_queries_page_destinations(client, saved_site):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from archivebox.core.models import Snapshot
    from archivebox.core.routes_util import build_snapshot_url

    snapshot = saved_site[0][0]
    for number in range(25):
        Snapshot.objects.create(
            url=f"https://unrelated.example/{number}",
            crawl=snapshot.crawl,
            config={"PERMISSIONS": "public"},
            output_size=100,
        )
    set_machine_config(REWRITE_ARCHIVED_LINKS=True)
    url = urlsplit(build_snapshot_url(str(snapshot.id), "dom/output.html"))
    with CaptureQueriesContext(connection) as queries:
        response = client.get(url.path, HTTP_HOST=url.netloc)
    assert response.status_code == 200
    assert f'href="http://{DOMAIN_HOST}/newest"'.encode() in response.content
    assert b"unrelated.example" not in response.content
    map_queries = [entry["sql"] for entry in queries if 'SELECT DISTINCT "core_snapshot"."url"' in entry["sql"]]
    assert len(map_queries) == 1
    assert '"core_snapshot"."url" IN (' in map_queries[0]


def test_query_snapshot_without_html_never_uses_another_queries_response(client, saved_site):
    from archivebox.core.models import Snapshot

    exact, output, body = saved_site[2]
    output.unlink()
    other = Snapshot.objects.create(
        url="https://news.ycombinator.com/from?site=other.example",
        crawl=exact.crawl,
        permissions="public",
        output_size=len(body),
    )
    response_file = other.output_dir / "responses/news.ycombinator.com/from"
    response_file.parent.mkdir(parents=True)
    response_file.write_bytes(body)
    response = client.get("/from?site=gatezh.com", HTTP_HOST=DOMAIN_HOST)
    assert response.status_code == 404


def test_original_asset_query_cannot_enable_raw_output(client, saved_site):
    snapshot, output, original = saved_site[0]
    stylesheet = output.parent / "style.css"
    stylesheet.write_text("body { color: red; }")
    output.write_bytes(original + b'<link rel="stylesheet" href="style.css?raw=1&amp;v=2#theme">')
    response = client.get("/", HTTP_HOST=DOMAIN_HOST)
    assert response.status_code == 200
    assert f"/_archivebox/files/{snapshot.pk}/dom/style.css?v=2#theme".encode() in response.content
    assert b"style.css?raw=" not in response.content
    assert b"style.css?raw=1" in output.read_bytes()


def test_large_saved_document_rewrite_preserves_embedded_payload_and_capture_bytes(client, saved_site):
    snapshot, output, body = saved_site[0]
    embedded = b"<!--" + b"embedded archive payload & < >\n" * 100000 + b"-->"
    source = body.replace(b"</body>", embedded + b"</body>")
    output.write_bytes(source)
    response = client.get("/", HTTP_HOST=DOMAIN_HOST)
    assert response.status_code == 200
    assert embedded in response.content
    assert response.content.count(b"<a ") == body.count(b"<a ")
    assert f'href="http://{DOMAIN_HOST}/newest"'.encode() in response.content
    assert f"/_archivebox/files/{snapshot.id}/dom/".encode() in response.content
    assert output.read_bytes() == source


@pytest.mark.parametrize("scheme,port", [("http", 80), ("https", 443), ("http", 8443)])
def test_domain_grant_serves_explicit_ports_without_authorizing_url_userinfo(admin_client, saved_site, scheme, port):
    from archivebox.core.models import ArchiveResult, Snapshot

    original, _output, body = saved_site[0]
    first = None
    for url in (
        f"{scheme}://news.ycombinator.com:{port}/port-page",
        f"{scheme}://news.ycombinator.com:password@other.example/secret",
        f"{scheme}://news.ycombinator.com.other.example/secret",
        f"{scheme}://news.ycombinator.comx/secret",
    ):
        snapshot = Snapshot.objects.create(url=url, crawl=original.crawl, config={"PERMISSIONS": "private"}, output_size=len(body))
        first = first or snapshot
        saved = snapshot.output_dir / "dom/output.html"
        saved.parent.mkdir(parents=True)
        saved.write_bytes(body)
        ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin="dom",
            hook_name="on_Snapshot__53_dom.js",
            status="succeeded",
            output_str="dom/output.html",
            output_files={"dom/output.html": {"size": len(body), "mimetype": "text/html"}},
            output_size=len(body),
        )
    auth = admin_client.get(
        "/admin/core/snapshot/auth/",
        {"snapshot": str(first.pk), "original_domain": "news.ycombinator.com", "next": "/port-page"},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert auth.status_code == 302
    grant = urlsplit(auth["Location"])
    snapshot_client = Client()
    assert snapshot_client.get(grant.path + "?" + grant.query, HTTP_HOST=DOMAIN_HOST).status_code == 302
    page = snapshot_client.get("/port-page", HTTP_HOST=DOMAIN_HOST)
    assert page.status_code == 200
    assert b"Hacker News" in page.content
    assert snapshot_client.get("/secret", HTTP_HOST=DOMAIN_HOST).status_code == 404
    assert snapshot_client.get("/secret", HTTP_HOST="other.example.archivebox.localhost:5797").status_code == 404


def test_original_domain_defers_wide_crawl_fields_but_keeps_owner_joined(saved_site, django_assert_num_queries):
    from django.contrib.auth.models import AnonymousUser
    from django.test import RequestFactory
    from archivebox.core.views import _visible_snapshots_for_domain

    request = RequestFactory().get("/", HTTP_HOST=DOMAIN_HOST)
    request.user = AnonymousUser()
    with django_assert_num_queries(1):
        rows = _visible_snapshots_for_domain(request, "news.ycombinator.com")
        assert {row.pk for row in rows} == {snapshot.pk for snapshot, _, _ in saved_site}
        for row in rows:
            assert {"urls", "config", "notes"} <= row.crawl.get_deferred_fields()
            assert row.crawl.created_by_id == saved_site[0][0].crawl.created_by_id
            assert row.output_dir == next(snapshot.output_dir for snapshot, _, _ in saved_site if snapshot.pk == row.pk)


@pytest.mark.parametrize("short_ref", [False, True])
def test_snapshot_defers_wide_crawl_fields_but_keeps_owner_joined(saved_site, django_assert_num_queries, short_ref):
    from archivebox.core.views import _find_snapshot_by_ref

    snapshot = saved_site[0][0]
    reference = snapshot.id.hex[-12:] if short_ref else str(snapshot.id)
    with django_assert_num_queries(1):
        row = _find_snapshot_by_ref(reference)
        assert row is not None
        assert row.pk == snapshot.pk
        assert {"urls", "config", "notes"} <= row.crawl.get_deferred_fields()
        assert row.crawl.created_by_id == snapshot.crawl.created_by_id
        assert row.output_dir == snapshot.output_dir


@pytest.mark.parametrize("permissions", ["public", "unlisted", "private"])
def test_original_domain_raw_output_keeps_exact_host_visibility_and_ranges(admin_client, saved_site, permissions):
    snapshot, _output, original = saved_site[0]
    snapshot.config = {**snapshot.config, "PERMISSIONS": permissions}
    snapshot.save(update_fields=["config"])
    path = f"/_archivebox/files/{snapshot.id}/dom/output.html?raw=1"
    anonymous = Client()
    response = anonymous.get(path, HTTP_HOST=DOMAIN_HOST, HTTP_RANGE="bytes=11-52")
    if permissions == "private":
        assert response.status_code == 404
        response = admin_client.get(path, HTTP_HOST=DOMAIN_HOST, HTTP_RANGE="bytes=11-52")
    assert response.status_code == 206
    assert response["Content-Range"] == f"bytes 11-52/{len(original)}"
    assert b"".join(streaming_content(response)) == original[11:53]
    requesting_client = admin_client if permissions == "private" else anonymous
    head = requesting_client.head(path, HTTP_HOST=DOMAIN_HOST.upper())
    assert head.status_code == 200
    assert head["Content-Length"] == str(len(original))
    assert head["Accept-Ranges"] == "bytes"
    assert admin_client.get(path, HTTP_HOST="other.example.archivebox.localhost:5797").status_code == 404
    assert anonymous.get(path.replace(str(snapshot.id), "bad-id"), HTTP_HOST=DOMAIN_HOST).status_code == 404


def test_original_domain_raw_output_keeps_existing_url_prefix_boundary(saved_site):
    from archivebox.core.models import Snapshot

    snapshot, _output, _original = saved_site[0]
    client = Client()
    path = f"/_archivebox/files/{snapshot.pk}/dom/output.html?raw=1"
    assert client.get(path, HTTP_HOST=DOMAIN_HOST).status_code == 200
    # Parsed hostname still matches, but the browser archive is only indexed
    # under the same stored HTTP(S) URL prefixes as ordinary domain snapshot.
    Snapshot.objects.filter(pk=snapshot.pk).update(url=snapshot.url.replace("https://", "ftp://", 1))
    assert client.get(path, HTTP_HOST=DOMAIN_HOST).status_code == 404


@pytest.mark.timeout(240)
def test_snapshot_finds_url_aliases_that_keep_escapes(client, saved_site, initialized_archive, httpserver, browser_runtime):
    import shutil
    from urllib.parse import unquote

    from archivebox.core.routes_util import get_snapshot_host
    from archivebox.tests.conftest import cli_env, run_archivebox_cmd

    # Capture the fixture image through Chrome so the writer determines the
    # on-disk names and relative symlinks, including the legacy literal names.
    paths = {
        "lib/a%7Cb.gif": "lib/a%7Cb.gif",
        "lib/a%20b.gif": "lib/a%20b.gif",
        "lib/%C3%A9.gif": "lib/%C3%A9.gif",
        "Caf%C3%A9%28USDA%29.gif": "Caf%C3%A9%28USDA%29.gif",  # codespell:ignore caf
        "lib/%c3%a9%20%28%2a%29.gif": "lib/%c3%a9%20%28%2a%29.gif",
        "callback%3A6761": "callback:6761",
        "w%2Ax.gif": "w*x.gif",
        "legacy:6761": "legacy:6761",
        "legacy*x.gif": "legacy*x.gif",
    }
    body = gzip.decompress((Path(__file__).parent / "fixtures/original-domain/assets/s.gif.gz").read_bytes())
    for path in paths:
        httpserver.expect_request("/" + unquote(path)).respond_with_data(body, content_type="image/gif")
    httpserver.expect_request("/").respond_with_data("".join(f'<img src="/{path}">' for path in paths), content_type="text/html")
    httpserver.expect_request("/favicon.ico").respond_with_data(status=204)
    url = httpserver.url_for("/")
    capture = run_archivebox_cmd(
        ["add", "--plugins=chrome,responses", url],
        cwd=initialized_archive,
        env=cli_env(ABXPKG_LIB_DIR=str(browser_runtime["lib_dir"]), CHROME_BINARY=str(browser_runtime["chrome_binary"]), URL_ALLOWLIST=""),
        timeout=200,
    )
    assert capture.returncode == 0, capture.stderr + capture.stdout

    # Loopback captures are private. Preserve the complete alias tree in
    # the oldest public fixture so snapshot must search past newer captures.
    snapshot = saved_site[0][0]
    root = snapshot.output_dir / "responses"
    (source,) = initialized_archive.glob("archive/**/responses/all")
    shutil.copytree(source.parent, root, symlinks=True)
    (root / str(urlsplit(url).hostname)).rename(root / "news.ycombinator.com")
    for newer, _output, _body in saved_site[1:]:
        (newer.output_dir / "responses/news.ycombinator.com").mkdir(parents=True, exist_ok=True)
    snapshot_host = get_snapshot_host(str(snapshot.id))
    for saved, requested in paths.items():
        # A newer writer can escape even the literal : and * in these URLs.
        # Require an actual saved alias before comparing snapshot bytes.
        aliases = {saved, saved.replace(":", "%3A").replace("*", "%2A")}
        assert any((root / "news.ycombinator.com" / name).is_symlink() for name in aliases)
        for host, prefix in ((DOMAIN_HOST, "/"), (snapshot_host, "/"), (snapshot_host, "/responses/news.ycombinator.com/")):
            uri = f"{prefix}{requested}?raw=1"
            # WSGI can omit the raw URI. Require reconstructed spellings
            # except where optional escapes need the original request bytes.
            extra = {"RAW_URI": uri} if "(" in unquote(requested) else {}
            response = client.get(uri, HTTP_HOST=host, **extra)
            assert response.status_code == 200, (host, uri)
            assert b"".join(streaming_content(response)) == body


def test_snapshot_treats_overlong_paths_as_missing(client, saved_site):
    from archivebox.core.routes_util import get_snapshot_host

    for host in (DOMAIN_HOST, get_snapshot_host(str(saved_site[0][0].id))):
        # The second fits as requested and exceeds PATH_MAX only once escaped.
        for path in ("x" * 256, "/".join(["%7C" * 85] * 20)):
            assert client.get(f"/{path}?raw=1", HTTP_HOST=host).status_code == 404
