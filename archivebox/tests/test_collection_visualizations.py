"""Real plugin routes, domain grouping, cursor pages and OS telemetry."""

import pytest

from archivebox.core.models import Snapshot
from archivebox.tests.conftest import ADMIN_TEST_HOST

pytestmark = pytest.mark.django_db


def test_archived_domain_icon_candidates_and_preferred_capture(admin_client, crawl):
    from pathlib import Path

    from archivebox.core.models import ArchiveResult
    from archivebox.core.routes_util import build_snapshot_url
    from archivebox.plugins.host import host
    from archivebox.storage.backends import archive_storage
    from archivebox.storage.models import File

    # A manifest import can have a saved icon without a corresponding hook
    # result. A later capture can also record the same icon through a hook.
    imported = Snapshot.objects.create(crawl=crawl, url="https://archivebox.io/")
    captured = Snapshot.objects.create(crawl=crawl, url="https://archivebox.io/robots.txt")
    icon = Path(__file__).parents[1] / "templates/static/favicon.ico"
    for snapshot in (imported, captured):
        path = snapshot.output_dir / "favicon/favicon.ico"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(icon.read_bytes())
        File.objects.create(snapshot=snapshot, path=str(path.relative_to(archive_storage().location)))
    ArchiveResult.objects.create(snapshot=captured, plugin="favicon", status="succeeded", output_str="favicon.ico")
    response = admin_client.get("/admin/graph/data/", {"scan": "icons", "domain": "archivebox.io"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    request = response.wsgi_request
    urls = [build_snapshot_url(str(s.pk), "favicon/favicon.ico", request=request) for s in (captured, imported)]
    assert response.json() == {"archivebox.io": urls}
    assert host.domain_favicons(request, ["archivebox.io"], preferred={"archivebox.io": str(captured.pk)}) == {"archivebox.io": urls[0]}


def test_graph_domain_pages_and_directed_discovery(admin_client, crawl):
    parent = Snapshot.objects.create(crawl=crawl, url="https://news.google.co.uk/one")
    Snapshot.objects.create(crawl=crawl, url="https://www.google.co.uk/two")
    Snapshot.objects.create(crawl=crawl, url="https://amazon.com/item", parent_snapshot=parent)
    response = admin_client.get("/admin/graph/data/", HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200, response.content
    nodes = {node["id"]: node for node in response.json()["nodes"]}
    assert nodes["google.co.uk"]["count"] == 2
    assert nodes["amazon.com"]["count"] == 1
    assert response.json()["links"] == [{"source": "google.co.uk", "target": "amazon.com", "value": 1, "strength": 1}]
    for domain, count in [("*.google.co.uk", 2), ("*.amazon.com", 1)]:
        response = admin_client.get("/admin/graph/data/", {"scan": "catalog", "domain": domain}, HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 200, response.content
        records = response.json()["records"]
        assert len(records) == count
        assert {r["domain"] for r in records} == {domain[2:]}
        if domain == "*.amazon.com":
            assert records[0]["parent"] == str(parent.pk)
    for params in ({"scan": "catalog", "after": "bad"}, {"scan": "catalog", "domain": "*.amazon.com", "after": "bad"}):
        assert admin_client.get("/admin/graph/data/", params, HTTP_HOST=ADMIN_TEST_HOST).status_code == 400


def test_visualizations_are_registered_private_and_self_contained(admin_client):
    from django.urls import resolve
    from django.test import Client
    from lxml.html import fromstring

    client = Client()

    for name, route, script in (("networkgraph", "graph", "graph.mjs"), ("bandwidth", "bandwidth", "bandwidth.mjs")):
        assert getattr(resolve(f"/admin/{route}/").func, "func").__module__ == f"abx_plugins.plugins.{name}.views"
        assert client.get(f"/admin/{route}/data/", HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
        page = admin_client.get(f"/admin/{route}/", HTTP_HOST=ADMIN_TEST_HOST)
        assert page.status_code == 200, page.content
        assert b'id="header"' in page.content
        assert b'class="breadcrumbs"' in page.content
        assert b"{% extends" not in page.content
        asset = admin_client.get(f"/admin/{route}/assets/{script}", HTTP_HOST=ADMIN_TEST_HOST)
        assert asset.status_code == 200
        assert len(b"".join(asset.streaming_content)) > 1000
        assert admin_client.post(f"/admin/{route}/data/", HTTP_HOST=ADMIN_TEST_HOST).status_code == 405
    dashboard = admin_client.get("/admin/", HTTP_HOST=ADMIN_TEST_HOST)
    assert dashboard.status_code == 200
    html = dashboard.content
    navbar = html.split(b'id="user-tools"', 1)[1].split(b"</nav>", 1)[0]
    assert b'href="/admin/graph/"' not in navbar
    assert b'href="/admin/bandwidth/"' not in navbar
    results_row = html.split(b'class="abx-admin-flow__row abx-admin-flow__row--grandchild"', 1)[1].split(b"</article>", 2)
    assert b"Archive Results" in results_row[0]
    assert b'href="/admin/graph/"' in results_row[1] and b"Graph Explorer" in results_row[1]
    server = fromstring(html).find_class("abx-admin-server")[0]
    assert server.xpath('.//a[@href="/admin/bandwidth/"]//strong[normalize-space()="Bandwidth"]')

    telemetry = admin_client.get("/admin/bandwidth/data/", HTTP_HOST=ADMIN_TEST_HOST)
    assert telemetry.status_code == 200, telemetry.content
    # Unrelated host interfaces are absent when this collection has no captures running.
    assert telemetry.json()["interfaces"] == []
    assert all(interface["rx"] >= 0 and interface["tx"] >= 0 for interface in telemetry.json()["interfaces"])


@pytest.mark.django_db(transaction=True)
def test_bandwidth_disk_history_without_processes(admin_client, crawl, cached_abxpkg_lib_dir):
    from datetime import timedelta

    from django.urls import reverse
    from django.utils import timezone
    from archivebox.core.models import ArchiveResult
    from archivebox.machine.models import Process
    from archivebox.workers.runner import run_crawl

    crawl.urls = "https://archivebox.io/\nhttps://archivebox.io/robots.txt"
    crawl.config = {"PLUGINS": "wget"}
    crawl.save()
    run_crawl(str(crawl.pk), show_progress=False)
    captures = ArchiveResult.objects.filter(snapshot__crawl=crawl, plugin="wget", status="succeeded")
    pids = list(captures.values_list("process_id", flat=True))
    assert len(set(pids)) == 2 and None not in pids
    # Delete the real hook processes through the admin to exercise SET_NULL
    # and verify that both the metadata and captured bytes outlive the logs.
    deleted = admin_client.post(
        reverse("admin:machine_process_changelist"),
        {"action": "delete_selected", "_selected_action": [str(pk) for pk in pids], "post": "yes"},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert deleted.status_code == 302
    assert not Process.objects.filter(pk__in=pids).exists()
    assert captures.filter(process__isnull=True).count() == 2
    # Equal timestamps must add both sizes, including after process cleanup.
    captures.update(start_ts=timezone.now() - timedelta(hours=2))
    size = 0
    for result in captures:
        assert result.output_size > 0
        assert any(path.is_file() and path.stat().st_size for path in result.output_dir.rglob("*"))
        size += result.output_size
    endpoint = "/admin/bandwidth/data/"

    def history(source, period="24h"):
        response = admin_client.get(endpoint, {"source": source, "range": period}, HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 200, response.content
        return response.json()

    data = history("disk")
    job = data["crawls"][str(crawl.pk)]
    totals = history("transfers")
    # The WARC is a second copy of the download. Only the host directories
    # contribute to transfer, while disk still includes every saved file.
    transfer = sum(
        meta["size"] for result in captures for path, meta in result.output_files.items() if "/" in path and not path.startswith("warc/")
    )
    assert 0 < transfer <= size
    assert totals["plugins"]["wget"]["bandwidth"] == totals["crawls"][str(crawl.pk)]["bandwidth"] == transfer
    assert sum(event["bytes"] for event in totals["events"].values()) == transfer
    assert sum(row["bandwidth"] for row in totals["sites"].values()) == transfer
    assert "archivebox.io" in totals["sites"] and "warc" not in totals["sites"]
    assert job["disk"] == history("plugins")["plugins"]["wget"]["disk"] == size
    assert job["snapshots"] == 2
    assert sum(row["disk"] for row in data["events"].values()) == size
    assert sum(row["snapshots"] for row in data["events"].values()) == 2
    for kind, key in (("crawls", str(crawl.pk)), ("plugins", "wget")):
        links = admin_client.get(endpoint, {"source": "links", "kind": kind, "id": key}, HTTP_HOST=ADMIN_TEST_HOST)
        assert set(links.json().values()) == {"https://archivebox.io/", "https://archivebox.io/robots.txt"}
    assert not data["sites"] and history("starts") == {}
    assert history("disk", "1h")["crawls"] == {}
    assert admin_client.get(endpoint, {"range": "bad"}, HTTP_HOST=ADMIN_TEST_HOST).status_code == 400


@pytest.mark.parametrize("offset", ["0", "-480"])
def test_hook_start_history_bounds_skipped_results(admin_client, crawl, offset):
    admin_client.cookies["GMT_OFFSET"] = offset
    from datetime import timedelta
    from django.utils import timezone
    from archivebox.core.models import ArchiveResult
    from archivebox.machine.models import Process

    # Filter decisions never start a process.
    start = timezone.now() - timedelta(minutes=1)
    snapshot = Snapshot.objects.create(crawl=crawl, url="https://news.ycombinator.com/")
    ArchiveResult.objects.create(snapshot=snapshot, plugin="title", process=Process.current(), start_ts=start)
    ArchiveResult.objects.create(snapshot=snapshot, plugin="wget", status="skipped", start_ts=timezone.now())
    endpoint = "/admin/bandwidth/data/"
    data = admin_client.get(endpoint, {"source": "disk", "range": "1h"}, HTTP_HOST=ADMIN_TEST_HOST).json()
    assert data["sites"]["ycombinator.com"]["hits"] == 1
    assert data["sites"]["ycombinator.com"]["snapshots"] == 1
    assert list(data["events"]) == [str(int(start.timestamp() // 60) * 60)]
    peaks = admin_client.get(endpoint, {"source": "starts", "range": "1h"}, HTTP_HOST=ADMIN_TEST_HOST).json()
    assert peaks["ycombinator.com"][1::2] == [1, 1]


def test_graph_stream_counts_every_capture_once(admin_client, crawl):
    parent = Snapshot.objects.create(crawl=crawl, url="https://news.google.co.uk/stream")
    Snapshot.objects.create(crawl=crawl, url="https://amazon.com/stream", parent_snapshot=parent)
    response = admin_client.get("/admin/graph/data/", {"scan": "overview"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    data = response.json()
    assert data["sampled"] == 2
    assert sum(node["count"] for node in data["nodes"]) == 2
    assert admin_client.get("/admin/graph/data/", {"scan": "catalog"}, HTTP_HOST=ADMIN_TEST_HOST).json()["cursor"] is None
    assert {"source": "google.co.uk", "target": "amazon.com", "value": 1, "strength": 1} in data["links"]
    assert admin_client.get("/admin/graph/data/?scan=catalog&after=bad", HTTP_HOST=ADMIN_TEST_HOST).status_code == 400


def test_graph_uses_saved_links_between_archived_urls(admin_client, crawl):
    import json

    source = Snapshot.objects.create(crawl=crawl, url="https://news.google.co.uk/article")
    Snapshot.objects.create(crawl=crawl, url="https://amazon.com/linked")
    directory = source.get_storage_path_for_version(source.fs_version) / "parse_dom_outlinks"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "urls.jsonl").write_text(json.dumps({"url": "https://amazon.com/linked"}) + "\n")
    response = admin_client.get("/admin/graph/data/", {"scan": "references", "id": str(source.pk), "resolve": 1}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200, response.content
    assert response.json()["sources"] == {str(source.pk): [["https://amazon.com/linked", "amazon.com", "parse_dom_outlinks"]]}
    assert [record["url"] for record in response.json()["records"]] == ["https://amazon.com/linked"]
    assert admin_client.get("/admin/graph/data/?scan=references&id=bad", HTTP_HOST=ADMIN_TEST_HOST).status_code == 400


def test_graph_excludes_schema_references_from_all_edges(admin_client, crawl):
    import json

    source = Snapshot.objects.create(crawl=crawl, url="https://example.com/article")
    references = {
        "w3.org": "https://www.w3.org/2000/svg",
        "schema.org": "https://schema.org/Article",
        "ogp.me": "https://ogp.me/ns",
        "w.org": "https://api.w.org/",
    }
    urls = [*references.values(), "https://amazon.com/item"]
    for url in urls:
        Snapshot.objects.create(crawl=crawl, url=url, parent_snapshot=source)
    directory = source.get_storage_path_for_version(source.fs_version) / "parse_dom_outlinks"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "urls.jsonl").write_text("\n".join(json.dumps({"url": url}) for url in urls))
    response = admin_client.get("/admin/graph/data/", {"scan": "overview"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    data = response.json()
    assert [(e["source"], e["target"], e["value"]) for e in data["links"]] == [("example.com", "amazon.com", 1)]
    assert all(node["id"] not in references for node in data["nodes"])
    response = admin_client.get("/admin/graph/data/", {"scan": "references", "id": str(source.pk)}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    assert response.json()["sources"] == {str(source.pk): [["https://amazon.com/item", "amazon.com", "parse_dom_outlinks"]]}


def test_public_domain_favicon_is_shared_and_cached(client, crawl, django_assert_num_queries):
    from pathlib import Path

    from django.core.cache import cache
    from django.urls import reverse
    from archivebox.core.models import ArchiveResult
    from archivebox.core.routes_util import domain_favicon_url
    from archivebox.plugins.discovery import plugin_modules
    from archivebox.plugins.host import host
    from archivebox.tests.conftest import WEB_TEST_HOST

    cache.clear()
    captured = Snapshot.objects.create(crawl=crawl, url="https://news.ycombinator.com/item?id=1", permissions="public")
    icon = captured.output_dir / "favicon/favicon.ico"
    icon.parent.mkdir(parents=True, exist_ok=True)
    icon.write_bytes((Path(__file__).parents[1] / "templates/static/favicon.ico").read_bytes())
    ArchiveResult.objects.create(snapshot=captured, plugin="favicon", status="succeeded", output_str="favicon.ico")
    other = Snapshot.objects.create(crawl=crawl, url="https://news.ycombinator.com/item?id=8863", permissions="public")
    ArchiveResult.objects.create(snapshot=other, plugin="favicon", status="succeeded", output_str="missing.ico")
    assert next(host.domain_favicon_files("news.ycombinator.com"))[0] == icon.read_bytes()
    assert not list(host.domain_favicon_files("other.ycombinator.com"))
    # The host and plugin ship separately. A catalog without the optional
    # Django app must leave missing icons empty rather than emit a dead URL.
    url = domain_favicon_url(other.url)
    if "favicon" not in plugin_modules("views"):
        assert url == ""
        return
    assert url == reverse("domain-favicon", args=["news.ycombinator.com"])
    response = client.get(url, HTTP_HOST=WEB_TEST_HOST)
    assert response.status_code == 200 and response["Content-Type"].startswith("image/")
    assert response.content and "public" in response["Cache-Control"]
    assert str(captured.pk) not in url
    assert client.get(reverse("domain-favicon", args=["other.ycombinator.com"]), HTTP_HOST=WEB_TEST_HOST).status_code == 204
    # The current plugin revalidates the source on every hit. The older
    # standalone app still caches the response without consulting the host.
    revalidates = "must-revalidate" in response["Cache-Control"]
    with django_assert_num_queries(1 if revalidates else 0):
        assert client.get(url, HTTP_HOST=WEB_TEST_HOST).content == response.content
    favicon = host.public_domain_favicon("news.ycombinator.com")
    assert favicon is not None
    assert favicon[0] == icon.read_bytes()
    Snapshot.objects.filter(pk=captured.pk).update(config={**captured.config, "PERMISSIONS": "private"})
    assert host.public_domain_favicon("news.ycombinator.com") is None
    if revalidates:
        assert client.get(url, HTTP_HOST=WEB_TEST_HOST).status_code == 204
