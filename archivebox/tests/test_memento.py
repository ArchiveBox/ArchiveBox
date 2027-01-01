# ci-workers: 2
# Reserve CPU for real Supervisor and Uvicorn startup on the test runner.
from archivebox.tests import require
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import gzip
import json
import shutil
from pathlib import Path
from urllib.parse import quote, urlsplit
from zipfile import ZipFile

import pytest
import requests
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils.http import http_date

from archivebox.core.models import ArchiveResult, Snapshot
from archivebox.core.routes_util import build_snapshot_detail_url, build_snapshot_url
from archivebox.crawls.models import Crawl


@pytest.fixture
def captures(admin_user, db):
    snapshots = []
    for day, permission in ((1, "public"), (3, "public"), (4, "unlisted"), (5, "private")):
        crawl = Crawl.objects.create(urls="https://example.com/page?a=1&b=%2F", created_by=admin_user)
        snapshot = Snapshot.objects.create(
            url=crawl.urls,
            crawl=crawl,
            bookmarked_at=datetime(2020, 1, day, tzinfo=UTC),
            downloaded_at=datetime(2026, 9, day, tzinfo=UTC),
            status=Snapshot.StatusChoices.SEALED,
            config={"PERMISSIONS": permission},
        )
        output = snapshot.output_dir / "singlefile" / "singlefile.html"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(f"<!doctype html><title>Capture {day}</title><p>Saved on day {day}</p>")
        ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin="singlefile",
            hook_name="on_Snapshot__50_singlefile",
            status=ArchiveResult.StatusChoices.SUCCEEDED,
            start_ts=snapshot.downloaded_at - timedelta(seconds=10),
            end_ts=snapshot.downloaded_at,
            output_size=output.stat().st_size,
            output_files={"singlefile.html": {"size": output.stat().st_size}},
        )
        snapshot.refresh_from_db()
        snapshots.append(snapshot)
    return snapshots


def fetch(client, url, method="get", **headers):
    parts = urlsplit(url)
    path = parts.path + (f"?{parts.query}" if parts.query else "")
    return getattr(client, method)(path, HTTP_HOST=parts.netloc or "web.archivebox.localhost:5797", **headers)


def capture_url(snapshot):
    return build_snapshot_detail_url(snapshot.archive_path_from_db)


@pytest.mark.django_db
def test_public_thumbnail_card_requests_a_small_image_only_for_the_list(client, captures):
    snapshot = captures[0]
    path = snapshot.output_dir / "screenshot/screenshot.png"
    path.parent.mkdir()
    shutil.copyfile(Path(__file__).parents[2] / "publicsite/assets/social-card.png", path)
    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="screenshot",
        status="succeeded",
        output_str=path.name,
        output_files={path.name: {"size": path.stat().st_size, "mimetype": "image/png"}},
    )
    card = build_snapshot_url(str(snapshot.id), f"_card/{result.pk}")
    assert b"screenshot.png?thumbnail=1" in fetch(client, card + "?_abx_thumbnail=1").content
    assert b"screenshot.png?thumbnail=1" not in fetch(client, card).content
    url = build_snapshot_url(str(snapshot.id), "screenshot/screenshot.png")
    small = fetch(client, url + "?thumbnail=1")
    assert small.status_code == 200 and small["Content-Type"] == "image/jpeg"
    assert len(small.content) < path.stat().st_size // 2
    assert b"".join(fetch(client, url).streaming_content) == path.read_bytes()
    partial = fetch(client, url + "?thumbnail=1", HTTP_RANGE="bytes=0-7")
    assert partial.status_code == 206 and b"".join(partial.streaming_content) == path.read_bytes()[:8]


@pytest.mark.django_db
def test_card_config_is_request_local_and_follows_committed_edits(client, captures):
    from archivebox.machine.models import Machine

    snapshot = captures[0]
    url = build_snapshot_url(str(snapshot.id), f"_card/{snapshot.archiveresult_set.get(plugin='singlefile').pk}")
    machine = Machine.current()
    Machine.objects.filter(pk=machine.pk).update(config={**(machine.config or {}), "FOOTER_INFO": "first"})
    first = fetch(client, url)
    assert first.status_code == 200
    assert first.wsgi_request.archivebox_config.FOOTER_INFO == "first"
    first.wsgi_request.archivebox_config.FOOTER_INFO = "local edit"
    second = fetch(client, url)
    assert second.status_code == 200
    assert second.wsgi_request.archivebox_config.FOOTER_INFO == "first"
    second.wsgi_request.archivebox_config.CHROME_ARGS.append("--request-local")
    second.wsgi_request.archivebox_config.SOCIALACCOUNT_PROVIDERS["local"] = {"scope": ["read"]}
    unchanged = fetch(client, url).wsgi_request.archivebox_config
    assert "--request-local" not in unchanged.CHROME_ARGS
    assert "local" not in unchanged.SOCIALACCOUNT_PROVIDERS
    Machine.objects.filter(pk=machine.pk).update(config={**(machine.config or {}), "FOOTER_INFO": "second"})
    third = fetch(client, url)
    assert third.status_code == 200
    assert third.wsgi_request.archivebox_config.FOOTER_INFO == "second"
    assert second.wsgi_request.archivebox_config.FOOTER_INFO == "first"


@pytest.mark.django_db
def test_card_reads_current_result_and_owner_without_selecting_other_capture_data(client, captures):
    snapshot = captures[0]
    result = snapshot.archiveresult_set.get(plugin="singlefile")
    url = build_snapshot_url(str(snapshot.id), f"_card/{result.pk}")
    with CaptureQueriesContext(connection) as queries:
        first = fetch(client, url)
    assert first.status_code == 200
    assert capture_url(snapshot) in first["Link"]
    selected = [query["sql"].split(" FROM ")[0] for query in queries if 'FROM "core_snapshot"' in query["sql"]]
    assert len(selected) == 1
    assert '"password"' not in selected[0]
    assert '"notes"' not in selected[0]
    assert '"config"' not in selected[0]

    ArchiveResult.objects.filter(pk=result.pk).update(output_str="replacement.html", output_files={"replacement.html": {"size": 20}})
    second = fetch(client, url)
    assert second.status_code == 200
    assert b"replacement.html" in second.content and b"replacement.html" not in first.content
    ArchiveResult.objects.filter(pk=result.pk).update(snapshot=captures[1], hook_name="on_Snapshot__51_singlefile")
    assert fetch(client, url).status_code == 404


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("viewer", ["anonymous", "member", "staff", "shared_staff"])
@pytest.mark.parametrize("current", [0, 2])
def test_capture_discovery_permissions(client, captures, django_user_model, viewer, current):
    hidden_owner = django_user_model.objects.create_user(username="hidden-capture-owner", password="testpassword")
    for snapshot in captures[2:]:
        snapshot.crawl.created_by = hidden_owner
        snapshot.crawl.save(update_fields=["created_by"])
    if viewer != "anonymous":
        user = django_user_model.objects.create_user(username="capture-viewer", password="testpassword", is_staff=viewer.endswith("staff"))
        if viewer == "shared_staff":
            for snapshot in captures[2:]:
                snapshot.shared_with.add(user)
        assert client.login(username=user.username, password="testpassword")

    path = urlsplit(capture_url(captures[current])).path
    visible = captures if viewer == "shared_staff" else captures[:2]
    for suffix in ("", "?format=link"):
        response = client.get(path + suffix, HTTP_HOST="admin.archivebox.localhost:5797")
        assert response.status_code == 200
        body = response.content.decode()
        if suffix:
            links = requests.utils.parse_header_links(body.replace("\n", ""))
            discovered = {link["url"] for link in links if link["rel"] == "memento"}
            assert discovered == {capture_url(snapshot) for snapshot in visible}
        for snapshot in captures:
            # Both formats link to the explicitly opened capture itself.
            expected = snapshot in visible or snapshot == captures[current]
            assert (str(snapshot.id) in body) == expected
        if viewer != "shared_staff" and current == 0:
            assert hidden_owner.username not in body


@pytest.mark.django_db(transaction=True)
def test_static_capture_export_includes_all_permissions(captures, tmp_path):
    snapshot = captures[0]
    snapshot.write_html_details(out_dir=tmp_path)
    body = (tmp_path / "index.html").read_text()
    for capture in captures:
        assert str(capture.id) in body


@pytest.fixture
def archive_files(captures):
    # Real Webrecorder capture: exercise ZIP and gzip bytes, not placeholder bundles.
    fixture = Path(__file__).parent / "fixtures/memento/iframetest.wacz"
    with ZipFile(fixture) as bundle:
        assert bundle.testzip() is None
        compressed = bundle.read("archive/data.warc.gz")
    files = {"capture.wacz": fixture.read_bytes(), "capture.warc.gz": compressed, "capture.warc": gzip.decompress(compressed)}
    for snapshot in captures:
        output_dir = snapshot.output_dir / "webrecorder"
        output_dir.mkdir()
        for name, content in files.items():
            (output_dir / name).write_bytes(content)
        ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin="webrecorder",
            hook_name="on_Snapshot__90_webrecorder",
            status=ArchiveResult.StatusChoices.SUCCEEDED,
            start_ts=snapshot.downloaded_at - timedelta(seconds=10),
            end_ts=snapshot.downloaded_at,
            output_size=sum(map(len, files.values())),
            output_files={name: {"size": len(content)} for name, content in files.items()},
        )
    return files


@pytest.mark.django_db(transaction=True)
def test_memento_archive_enclosures(client, captures, archive_files):
    snapshot = captures[0]
    response = fetch(client, capture_url(snapshot))
    links = requests.utils.parse_header_links(response["Link"])
    enclosures = [link for link in links if link["rel"] == "enclosure"]
    assert len(enclosures) == 3
    types = {"capture.wacz": "application/wacz", "capture.warc": "application/warc", "capture.warc.gz": "application/gzip"}
    for link in enclosures:
        name = urlsplit(link["url"]).path.rsplit("/", 1)[-1]
        assert link["type"] == types[name]
        assert link["anchor"] == capture_url(snapshot)
        assert urlsplit(link["url"]).query == "raw=1"
        for method in ("get", "head"):
            download = fetch(client, link["url"], method)
            assert download.status_code == 200
            assert download["Content-Type"] == types[name]
            assert "Content-Encoding" not in download
            assert "Memento-Datetime" not in download
            assert int(download["Content-Length"]) == len(archive_files[name])
            if method == "get":
                assert b"".join(download.streaming_content) == archive_files[name]
            else:
                assert not download.streaming
                assert download.content == b""
        partial = fetch(client, link["url"], HTTP_RANGE="bytes=0-9")
        assert partial.status_code == 206
        assert b"".join(partial.streaming_content) == archive_files[name][:10]
        assert "Content-Encoding" not in partial
        assert "Memento-Datetime" not in partial

    timemap = fetch(client, capture_url(snapshot) + "?format=link").content.decode()
    assert timemap.count('rel="enclosure"') == 6
    for capture in captures[:2]:
        assert f'anchor="{capture_url(capture)}"' in timemap
    for hidden in captures[2:]:
        assert str(hidden.id) not in timemap
    private_download = build_snapshot_url(str(captures[-1].id), "webrecorder/capture.wacz") + "?raw=1"
    assert fetch(client, private_download).status_code in (302, 403)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("name,mime", [("capture.wacz", "application/wacz"), ("capture.warc.gz", "application/gzip")])
def test_memento_archive_live_range(live_server, captures, archive_files, name, mime):
    url = urlsplit(build_snapshot_url(str(captures[0].id), "webrecorder/" + name))
    with requests.Session() as session:
        session.trust_env = False
        response = session.get(
            live_server.url + url.path + "?raw=1",
            headers={"Host": url.netloc, "Range": "bytes=0-31"},
            timeout=10,
        )
    assert response.status_code == 206
    assert response.content == archive_files[name][:32]
    assert response.headers["Content-Type"] == mime
    assert "Content-Encoding" not in response.headers


@pytest.mark.django_db(transaction=True)
def test_snapshot_server_timing_preserves_saved_response(live_server, captures):
    snapshot = captures[0]
    path = "singlefile/singlefile.html"
    url = urlsplit(build_snapshot_url(str(snapshot.id), path))
    original = (snapshot.output_dir / path).read_bytes()
    with requests.Session() as session:
        session.trust_env = False
        response = session.get(live_server.url + url.path + "?raw=1", headers={"Host": url.netloc}, timeout=10)
    assert response.status_code == 200
    assert response.content == original
    assert response.headers["Memento-Datetime"] == http_date(snapshot.downloaded_at.timestamp())
    assert 'rel="original"' in response.headers["Link"]
    timings = dict(part.strip().split(";dur=") for part in response.headers["Server-Timing"].split(","))
    assert {"snapshot", "snapshot_cpu", "snapshot_file"} <= timings.keys()
    assert 0 <= float(timings["snapshot_file"]) <= float(timings["snapshot"])
    assert float(timings["snapshot_cpu"]) >= 0
    assert (snapshot.output_dir / path).read_bytes() == original


@pytest.mark.django_db(transaction=True)
def test_memento_existing_routes(client, captures):
    first, latest, unlisted, private = captures
    gate = "/archive/" + quote(first.url, safe=":/")
    response = fetch(client, gate, HTTP_ACCEPT_DATETIME=http_date(first.downloaded_at.timestamp()))
    assert response.status_code == 302
    assert response["Location"] == capture_url(first)
    assert "accept-datetime" in response["Vary"].lower()
    assert "Memento-Datetime" not in response
    assert 'rel="original"' in response["Link"]

    for method in ("get", "head"):
        response = fetch(client, capture_url(first), method)
        assert response.status_code == 200
        assert response["Memento-Datetime"] == http_date(first.downloaded_at.timestamp())
        assert f'<{first.url}>; rel="original"' in response["Link"]
        assert 'rel="timegate"' in response["Link"]
        response = fetch(client, capture_url(first) + "?format=link", method)
        assert response.status_code == 200
        assert response["Content-Type"].startswith("application/link-format")
        assert "Memento-Datetime" not in response
        if method == "get":
            body = response.content.decode()
            assert capture_url(first) in body and capture_url(latest) in body
            assert capture_url(unlisted) not in body and capture_url(private) not in body
            assert body.count('rel="memento"') == 2
            assert http_date(first.downloaded_at.timestamp()) in body
        else:
            assert response.content == b""

    output_url = build_snapshot_url(str(first.id), "singlefile/singlefile.html")
    response = fetch(client, output_url)
    assert response.status_code == 200
    assert response["Memento-Datetime"] == http_date(first.downloaded_at.timestamp())


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("dated", [False, True])
@pytest.mark.parametrize("representation", ["detail", "raw", "viewer", "redirect", "card"])
def test_capture_representations_link_original_canonical(client, captures, dated, representation):
    snapshot = captures[0]
    if not dated:
        snapshot.downloaded_at = None
        snapshot.save(update_fields=["downloaded_at"])
    output = "singlefile/singlefile.html"
    urls = {
        "detail": capture_url(snapshot),
        "raw": build_snapshot_url(str(snapshot.id), output) + "?raw=1",
        "viewer": build_snapshot_url(str(snapshot.id), output) + "?preview=1",
        "redirect": capture_url(snapshot) + "/" + output,
        "card": build_snapshot_url(str(snapshot.id), f"_card/{snapshot.archiveresult_set.get(plugin='singlefile').pk}"),
    }
    response = fetch(client, urls[representation])
    assert response.status_code == (302 if representation == "redirect" else 200)
    links = {link["rel"]: link["url"] for link in requests.utils.parse_header_links(response.get("Link", ""))}
    assert links["canonical"] == links["original"] == snapshot.url
    assert links["timemap"] == capture_url(snapshot) + "?format=link"
    assert urlsplit(links["timegate"]).path == "/archive/" + quote(snapshot.url, safe=":/")
    if dated and representation != "redirect":
        assert response["Memento-Datetime"] == http_date(require(snapshot.downloaded_at).timestamp())
    else:
        assert "Memento-Datetime" not in response
    response.close()


@pytest.mark.django_db(transaction=True)
def test_crawler_raw_memento_links_do_not_load_manifests(client, captures):
    snapshot = captures[0]
    path = "dom/output.html"
    output = snapshot.output_dir / path
    output.parent.mkdir()
    content = b"<!doctype html><title>Saved DOM</title><p>Original saved bytes</p>"
    output.write_bytes(content)
    with CaptureQueriesContext(connection) as queries:
        response = fetch(client, build_snapshot_url(str(snapshot.id), path), HTTP_USER_AGENT="ChatGPT-User/1.0")
    assert response.status_code == 200
    assert response["Memento-Datetime"] == http_date(snapshot.downloaded_at.timestamp())
    links = {link["rel"]: link["url"] for link in requests.utils.parse_header_links(response["Link"])}
    assert links["original"] == links["canonical"] == snapshot.url
    assert links["timemap"] == capture_url(snapshot) + "?format=link"
    assert "enclosure" not in links
    assert not any('"core_archiveresult"' in query["sql"] for query in queries)
    assert b"".join(response.streaming_content) == content
    response.close()


@pytest.mark.django_db(transaction=True)
def test_wacz_viewer_has_capture_headers_but_bundle_has_no_capture_date(client, captures, archive_files):
    snapshot = captures[0]
    url = build_snapshot_url(str(snapshot.id), "webrecorder/capture.wacz")
    viewer = fetch(client, url + "?preview=1")
    assert viewer.status_code == 200
    assert viewer["Content-Type"].startswith("text/html")
    assert viewer["Memento-Datetime"] == http_date(snapshot.downloaded_at.timestamp())
    links = {link["rel"]: link["url"] for link in requests.utils.parse_header_links(viewer["Link"])}
    assert links["canonical"] == links["original"] == snapshot.url
    assert links["timemap"] == capture_url(snapshot) + "?format=link"
    download = fetch(client, url + "?raw=1")
    assert download.status_code == 200
    assert "Memento-Datetime" not in download
    links = {link["rel"]: link["url"] for link in requests.utils.parse_header_links(download["Link"])}
    assert links["canonical"] == links["original"] == snapshot.url
    assert b"".join(download.streaming_content) == archive_files["capture.wacz"]
    download.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("day,selected", [(None, 1), (1, 0), (2, 0), (3, 1), (9, 1)])
def test_timegate_selection(client, captures, day, selected):
    headers = {} if day is None else {"HTTP_ACCEPT_DATETIME": http_date(datetime(2026, 9, day, tzinfo=UTC).timestamp())}
    response = fetch(client, "/archive/" + quote(captures[0].url, safe=":/"), **headers)
    assert response.status_code == 302
    assert response["Location"] == capture_url(captures[selected])


@pytest.mark.django_db(transaction=True)
def test_timegate_errors_and_no_fuzzy_matches(client, captures):
    gate = "/archive/" + quote(captures[0].url, safe=":/")
    for date in ("garbage", "", "Sun, 06 Nov 1994 08:49:37 +0000"):
        assert fetch(client, gate, HTTP_ACCEPT_DATETIME=date).status_code == 400
    for url in ("https://example.com/page", "http://example.com/page?a=1&b=%2F", "https://example.com/missing"):
        assert fetch(client, "/archive/" + quote(url, safe=":/")).status_code == 404


@pytest.mark.django_db(transaction=True)
def test_memento_private_access_and_incomplete_capture(client, captures):
    first, _, unlisted, private = captures
    assert fetch(client, capture_url(unlisted)).status_code == 200
    response = fetch(client, capture_url(private))
    assert response.status_code in (302, 403)
    assert "Memento-Datetime" not in response and "Link" not in response
    first.downloaded_at = None
    first.save(update_fields=["downloaded_at"])
    response = fetch(client, capture_url(first))
    assert response.status_code == 200
    assert "Memento-Datetime" not in response
    response = fetch(client, capture_url(unlisted) + "?format=link")
    assert capture_url(first) not in response.content.decode()


@pytest.mark.django_db(transaction=True)
def test_memento_authenticated_discovery(client, captures, admin_user, archive_files):
    assert client.login(username=admin_user.username, password="testpassword")
    url = urlsplit(capture_url(captures[0]))
    with CaptureQueriesContext(connection) as queries:
        response = client.get(url.path + "?format=link", HTTP_HOST="admin.archivebox.localhost:5797")
    assert response.status_code == 200
    assert response.content.decode().count('rel="memento"') == 4
    assert response.content.decode().count('rel="enclosure"') == 12
    assert response["Cache-Control"] == "private, no-store"
    assert "Cookie" in response["Vary"]
    manifest_queries = [query["sql"] for query in queries if '"core_archiveresult"."output_files"' in query["sql"]]
    assert len(manifest_queries) == 1, manifest_queries


@pytest.mark.django_db(transaction=True)
def test_memento_discovery_is_read_only(client, captures, archive_files):
    with CaptureQueriesContext(connection) as queries:
        assert fetch(client, capture_url(captures[0]) + "?format=link").status_code == 200
        assert fetch(client, "/archive/" + quote(captures[0].url, safe=":/")).status_code == 302
    assert queries.captured_queries
    assert all(query["sql"].lstrip().split()[0].upper() == "SELECT" for query in queries.captured_queries)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("host", ["web.archivebox.localhost", "archive.example.test"])
def test_memento_live_http(live_server, captures, host):
    first = captures[0]
    session = requests.Session()
    session.trust_env = False

    def get(url, method="GET", **headers):
        parts = urlsplit(url)
        return session.request(
            method,
            live_server.url + parts.path + (f"?{parts.query}" if parts.query else ""),
            headers={"Host": parts.netloc or host, **headers},
            allow_redirects=False,
            timeout=10,
        )

    gate = "/archive/" + first.url
    # Exercise an unencoded source query as well as the encoded advertised URI.
    response = get(gate, **{"Accept-Datetime": http_date(first.downloaded_at.timestamp() - 86400)})
    assert response.status_code == 302
    assert "accept-datetime" in response.headers["Vary"].lower()
    target = response.headers["Location"]
    assert str(first.id) in target
    response = get(target)
    assert response.status_code == 200
    for capture in captures:
        assert (str(capture.id) in response.text) == (capture in captures[:2])
    assert response.headers["Memento-Datetime"] == http_date(first.downloaded_at.timestamp())
    assert response.content
    links = {link["rel"]: link["url"] for link in requests.utils.parse_header_links(response.headers["Link"])}
    advertised = get(links["timegate"], **{"Accept-Datetime": http_date(first.downloaded_at.timestamp())})
    assert advertised.status_code == 302 and advertised.headers["Location"] == target
    response = get(target, method="HEAD", **{"Accept-Datetime": http_date(captures[1].downloaded_at.timestamp())})
    assert response.status_code == 200
    assert response.content == b""
    assert response.headers["Memento-Datetime"] == http_date(first.downloaded_at.timestamp())
    response = get(target + "?format=link")
    assert response.status_code == 200
    assert response.headers["Content-Type"].startswith("application/link-format")
    assert response.text.count('rel="memento"') == 2
    assert "Memento-Datetime" not in response.headers
    output = target + "/singlefile/singlefile.html"
    response = get(output)
    assert response.status_code == 302
    response = get(response.headers["Location"])
    assert response.status_code == 200
    assert "Saved on day 1" in response.text
    assert response.headers["Memento-Datetime"] == http_date(first.downloaded_at.timestamp())
    session.close()


@pytest.mark.django_db(transaction=True)
def test_memento_excludes_application_and_auxiliary_files(client, captures):
    snapshot = captures[0]
    (snapshot.output_dir / "singlefile" / "stdout.log").write_text("A capture log")
    for path in ("singlefile/stdout.log", "singlefile/"):
        response = fetch(client, build_snapshot_url(str(snapshot.id), path) + "?files=1")
        assert response.status_code == 200
        assert "Memento-Datetime" not in response
        links = {link["rel"]: link["url"] for link in requests.utils.parse_header_links(response["Link"])}
        assert links["canonical"] == links["original"] == snapshot.url
    response = fetch(client, build_snapshot_url(str(snapshot.id), "singlefile/missing.html"))
    assert response.status_code == 404
    assert "Memento-Datetime" not in response


@pytest.mark.django_db(transaction=True)
def test_memento_range_and_conditional_responses(client, captures):
    snapshot = captures[0]
    path = "singlefile/singlefile.html"
    content = (snapshot.output_dir / path).read_bytes()
    digest = sha256(content).hexdigest()
    hashes = snapshot.output_dir / "hashes" / "hashes.json"
    hashes.parent.mkdir()
    hashes.write_text(json.dumps({"files": [{"path": path, "hash": digest}]}))
    seal = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="hashes",
        status="succeeded",
        output_files={"hashes.json": {"size": hashes.stat().st_size}},
    )
    revision = f"{seal.id.hex}-{seal.modified_at.isoformat()}"
    validator = sha256(f"{revision}:{path}".encode()).hexdigest()
    url = build_snapshot_url(str(snapshot.id), path) + "?raw=1"
    response = fetch(client, url, HTTP_RANGE="bytes=0-9")
    assert response.status_code == 206
    assert b"".join(response.streaming_content) == content[:10]
    assert response["ETag"] == f'"{validator}"'
    assert response["Memento-Datetime"] == http_date(snapshot.downloaded_at.timestamp())
    response = fetch(client, url, HTTP_IF_NONE_MATCH=f'"{validator}"')
    assert response.status_code == 304
    assert response.content == b""
    assert response["ETag"] == f'"{validator}"'
    assert response["Memento-Datetime"] == http_date(snapshot.downloaded_at.timestamp())
    assert 'rel="original"' in response["Link"]

    # A newer result can republish this exact path after the seal. The old
    # validator must then miss even if the mtime still rounds to the same second.
    result = snapshot.archiveresult_set.get(plugin="singlefile")
    replacement = content + b"<!-- recaptured -->"
    (snapshot.output_dir / path).write_bytes(replacement)
    result.output_files = {"singlefile.html": {"size": len(replacement)}}
    result.save(update_fields=["output_files", "modified_at"])
    response = fetch(client, url, HTTP_IF_NONE_MATCH=f'"{validator}"', HTTP_IF_MODIFIED_SINCE=http_date())
    assert response.status_code == 200
    assert response["ETag"] != f'"{validator}"'
    assert b"".join(response.streaming_content) == replacement
    response = fetch(client, url, HTTP_IF_NONE_MATCH=response["ETag"])
    assert response.status_code == 304


@pytest.mark.django_db(transaction=True)
def test_raw_output_enclosures_only_resolve_archive_paths(client, captures, archive_files):
    import sys

    from archivebox.memento.views import _enclosures

    snapshot = captures[0]
    directory = snapshot.output_dir / "responses"
    directory.mkdir()
    files = {}
    for index in range(64):
        name = f"asset-{index}.txt"
        path = directory / name
        path.write_text(f"Captured asset {index}")
        files[name] = {"size": path.stat().st_size, "mimetype": "text/plain"}
    ArchiveResult.objects.create(snapshot=snapshot, plugin="responses", status="succeeded", output_files=files)
    resolved_paths = []

    def observe(frame, event, _arg):
        if event == "call" and frame.f_code is ArchiveResult.output_file_path.__code__:
            if frame.f_back is not None and frame.f_back.f_code is _enclosures.__code__:
                resolved_paths.append(frame.f_locals["path"])

    # Observe real call frames on this request thread, not cProfile's aggregate
    # caller attribution (which can misattribute calls across other threads).
    previous_profile = sys.getprofile()
    try:
        sys.setprofile(observe)
        with CaptureQueriesContext(connection) as queries:
            response = fetch(client, build_snapshot_url(str(snapshot.id), "singlefile/singlefile.html") + "?raw=1")
    finally:
        sys.setprofile(previous_profile)
    assert response.status_code == 200
    assert b"Saved on day 1" in b"".join(response.streaming_content)
    assert len([link for link in requests.utils.parse_header_links(response["Link"]) if link["rel"] == "enclosure"]) == 3
    assert len(resolved_paths) == 3, resolved_paths
    assert set(resolved_paths) == set(archive_files), resolved_paths
    manifest_queries = [query["sql"] for query in queries if '"core_archiveresult"."output_files"' in query["sql"]]
    enclosure_query = manifest_queries[-1]
    assert '"output_str"' not in enclosure_query.split(" FROM ")[0]
    assert "\"status\" = 'succeeded'" in enclosure_query
    # Filtering after ORM hydration still decodes every unrelated asset on
    # each thumbnail card, full card and raw response. Check the actual rows returned.
    with connection.cursor() as cursor:
        cursor.execute(enclosure_query)
        rows = cursor.fetchall()
    assert len(rows) == 1 and "webrecorder" in rows[0]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("viewer", ["anonymous", "member", "staff", "shared_staff", "inactive_staff"])
def test_timegate_bounded_projection_preserves_ties_and_permissions(admin_user, django_user_model, viewer):
    from django.contrib.auth.models import AnonymousUser
    from django.test import RequestFactory
    from archivebox.core.routes_util import build_snapshot_detail_url
    from archivebox.memento.views import _links, timegate_response
    from django.http import Http404

    url = "https://www.freebsd.org/ties"
    dt = datetime(2026, 1, 1, tzinfo=UTC)
    crawls = [Crawl(created_by=admin_user, urls=url, config={"HEAVY": "x" * 10000}) for _ in range(8)]
    Crawl.objects.bulk_create(crawls)
    rows = [
        Snapshot(
            timestamp=str(1710000000 + i),
            url=url,
            crawl=crawls[i],
            bookmarked_at=dt,
            downloaded_at=dt + timedelta(seconds=(i // 2) * 10),
            fs_version="0.9.5" if i % 2 else "0.7.0",
            output_size=1,
            config={"PERMISSIONS": "public" if i < 4 else ("unlisted" if i < 6 else "private")},
        )
        for i in range(8)
    ]
    Snapshot.objects.bulk_create(rows)
    request = RequestFactory().get("/archive/" + url)
    request.user = (
        AnonymousUser()
        if viewer == "anonymous"
        else django_user_model.objects.create_user(username=viewer, is_staff=viewer.endswith("staff"), is_active=viewer != "inactive_staff")
    )
    if viewer == "shared_staff":
        for snapshot in rows[4:]:
            snapshot.shared_with.add(request.user)
    visible = sorted(rows if viewer == "shared_staff" else rows[:4], key=lambda x: (x.downloaded_at, x.id))
    for seconds in [None, -10, 0, 5, 10, 15, 25, 35]:
        user = request.user
        headers = {} if seconds is None else {"HTTP_ACCEPT_DATETIME": http_date((dt + timedelta(seconds=seconds)).timestamp())}
        request = RequestFactory().get(
            "/archive/" + url,
            headers={key.removeprefix("HTTP_").replace("_", "-"): value for key, value in headers.items()},
        )
        request.user = user
        expected = (
            visible[-1] if seconds is None else min(visible, key=lambda x: abs((require(x.downloaded_at) - dt).total_seconds() - seconds))
        )
        with CaptureQueriesContext(connection) as queries:
            response = timegate_response(request, url)
        assert response.status_code == 302
        assert response["Location"] == build_snapshot_detail_url(expected.archive_path_from_db, request=request)
        assert response["Link"] == ", ".join(_links(request, expected))
        assert response["Vary"] == "Accept-Datetime"
        assert response["Cache-Control"] == "private, no-store"
        assert "Memento-Datetime" not in response
        capture_queries = [q["sql"] for q in queries if 'FROM "core_snapshot"' in q["sql"]]
        assert len(capture_queries) == (1 if seconds is None else 2)
        assert all(
            "LIMIT 1" in sql and '"crawls_crawl"."urls"' not in sql and '"auth_user"."password"' not in sql for sql in capture_queries
        )
    with pytest.raises(Http404):
        timegate_response(request, url + "/missing")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("viewer", ["anonymous", "staff"])
@pytest.mark.parametrize("manifest_kind", ["mapping", "paths", "records", "json", "single", "empty"])
def test_timemap_projects_paths_and_preserves_legacy_manifests(captures, archive_files, admin_user, viewer, manifest_kind):
    from django.contrib.auth.models import AnonymousUser
    from django.test import RequestFactory
    from archivebox.memento.views import _captures, _enclosures, _links, timemap_response

    manifests = {
        "mapping": {"capture.warc": {"size": 12}, "capture.wacz": {"root_relative": True}, "../escape.warc": {}},
        "paths": ["capture.warc", "capture.wacz"],
        "records": [{"path": "capture.warc", "size": 12}, {"path": "capture.wacz", "root_relative": True}],
        "json": json.dumps({"capture.warc": {"size": 12}}),
        "single": "capture.warc",
        "empty": {},
    }
    ArchiveResult.objects.filter(plugin="webrecorder").update(
        output_files=manifests[manifest_kind],
        output_str="capture log\n" * 1000,
        output_json={"detail": "x" * 10000},
    )
    Snapshot.objects.filter(pk=captures[0].pk).update(fs_version="0.7.0")
    snapshot = Snapshot.objects.select_related("crawl__created_by").get(pk=captures[0].pk)
    request = RequestFactory().get("/ignored")
    request.user = admin_user if viewer == "staff" else AnonymousUser()
    # Build the same complete link document from full rows; the projected view
    # must preserve legacy manifests, permission membership and enclosure order.
    links = _links(request, snapshot, relation="self")
    for capture in _captures(request, snapshot.url).prefetch_related("archiveresult_set"):
        url = build_snapshot_detail_url(capture.archive_path_from_db, request=request)
        links.append(f'<{url}>; rel="memento"; datetime="{http_date(capture.downloaded_at.timestamp())}"')
        links.extend(_enclosures(request, capture))
    with CaptureQueriesContext(connection) as queries:
        response = timemap_response(request, snapshot)
    assert response.status_code == 200
    assert response.content.decode() == ",\n".join(links) + "\n"
    assert response["Link"] == ", ".join(links[:4])
    assert response["Cache-Control"] == "private, no-store"
    assert response["Content-Type"].startswith("application/link-format")
    assert len(queries) == 2
    selected = " ".join(query["sql"].split(" FROM ")[0] for query in queries)
    for unwanted in ['"output_str"', '"output_json"', '"password"', '"urls"', '"config"']:
        assert unwanted not in selected


@pytest.mark.django_db(transaction=True)
def test_public_card_cache_through_uvicorn(initialized_archive, archivebox_daemon_server):
    from archivebox.core.routes_util import get_snapshot_host
    from archivebox.tests.test_orm_helpers import use_archivebox_db

    base = "http://archivebox.localhost"
    with use_archivebox_db(initialized_archive):
        crawl = Crawl.objects.create(urls="https://news.ycombinator.com/", status="sealed", retry_at=None)
        snapshot = Snapshot.objects.create(crawl=crawl, url=crawl.urls, status="sealed", retry_at=None, config={"PERMISSIONS": "public"})
        result = ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin="singlefile",
            hook_name="on_Snapshot__50_singlefile",
            status="succeeded",
            output_files={"singlefile.html": {"size": 100}},
        )
        other = ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin="screenshot",
            hook_name="on_Snapshot__51_screenshot",
            status="succeeded",
            output_files={"screenshot.png": {"size": 100}},
        )
        host = get_snapshot_host(str(snapshot.pk), overrides={"BASE_URL": base})
    server = archivebox_daemon_server(
        BASE_URL=base,
        ALLOWED_HOSTS="*",
        SERVER_SECURITY_MODE="safe-subdomains-fullreplay",
        WEB_CONCURRENCY="1",
        SEARCH_BACKEND_ENGINE="sqlite",
    )
    server.wait_for_workers(("worker_uvicorn",))
    url = f"http://127.0.0.1:{server.port}/_card/{result.pk}"
    headers = {"Host": host}
    with requests.Session() as client:
        first = client.get(url, headers=headers, timeout=5)
        assert first.status_code == 200 and b"singlefile.html" in first.content
        second = client.get(url, headers=headers, timeout=5)
        assert "card_cache" in second.headers["Server-Timing"]
        assert second.content == first.content
        for name in ("Content-Security-Policy", "Cache-Control", "Vary", "Link", "Referrer-Policy", "Content-Length"):
            assert first.headers[name] == second.headers[name]
        thumbnail = client.get(url + "?_abx_thumbnail=1", headers=headers, timeout=5)
        assert thumbnail.status_code == 200 and thumbnail.content != first.content
        for extra in ({"Cookie": "sessionid=unused"}, {"Cache-Control": "no-cache"}, {"User-Agent": "Googlebot"}):
            response = client.get(url, headers={**headers, **extra}, timeout=5)
            assert "card_cache" not in response.headers.get("Server-Timing", "")

        # Browser frames include a build revision. Reuse only the exact variant,
        # including the snapshot host and the crawler's User-Agent.
        revision = url + "?_abx_rev=123.456-abc"
        proxy = {**headers, "CF-Warp-Tag-Id": "1", "X-Forwarded-Proto": "https"}
        original = client.get(revision, headers={**proxy, "CF-Ray": "a"}, timeout=5)
        assert original.status_code == 200 and "card_cache" not in original.headers["Server-Timing"]
        repeated = client.get(revision, headers={**proxy, "CF-Ray": "b"}, timeout=5)
        assert "card_cache" in repeated.headers["Server-Timing"] and repeated.content == original.content
        wrong_host = client.get(url, headers={"Host": "snap-000000000000.archivebox.localhost"}, timeout=5)
        assert wrong_host.status_code == 404

        # A page requests different documents from the same host together.
        # Compare all of them to the regular Django path and include an ID
        # that doesn't belong to this snapshot in the same burst.
        image_url = f"http://127.0.0.1:{server.port}/_card/{other.pk}"
        image = client.get(image_url, headers={**headers, "Cache-Control": "no-cache"}, timeout=5)
        assert image.status_code == 200 and b"screenshot.png" in image.content
        paths = (url, image_url, f"http://127.0.0.1:{server.port}/_card/{snapshot.pk}") * 3
        with ThreadPoolExecutor(max_workers=len(paths)) as pool:
            futures = [pool.submit(requests.get, f"{path}?_abx_rev={i}", headers=headers, timeout=5) for i, path in enumerate(paths)]
            for path, future in zip(paths, futures, strict=True):
                response = future.result()
                if path not in (url, image_url):
                    assert response.status_code == 404
                    continue
                expected = first if path == url else image
                assert response.status_code == 200 and response.content == expected.content
                for name in ("Link", "Content-Security-Policy", "Cache-Control", "Content-Length"):
                    assert response.headers[name] == expected.headers[name]

        # A separate writer can replace or revoke output without updating modified_at.
        with use_archivebox_db(initialized_archive):
            ArchiveResult.objects.filter(pk=result.pk).update(
                output_str="replacement.html",
                output_files={"replacement.html": {"size": 20}},
            )
        changed = client.get(url, headers=headers, timeout=5)
        assert b"replacement.html" in changed.content and b"replacement.html" not in first.content
        with use_archivebox_db(initialized_archive):
            Snapshot.objects.filter(pk=snapshot.pk).update(config={"PERMISSIONS": "private"})
        denied = client.get(url, headers=headers, timeout=5, allow_redirects=False)
        assert denied.status_code == 302 and "/admin/core/snapshot/auth/" in denied.headers["Location"]
        assert b"replacement.html" not in denied.content
