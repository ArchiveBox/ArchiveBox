"""Site export preserves real recorded WACZs and their random-access layout."""

import hashlib
import json
import struct
import zipfile
from pathlib import Path

import pytest

from archivebox.exports.wacz import write_site_wacz


def test_site_wacz_preserves_recordings_and_snapshot_offsets(tmp_path):
    fixtures = Path(__file__).parent / "fixtures"
    sources = [fixtures / "memento/iframetest.wacz", fixtures / "responsive-images/google-drive.wacz"]
    before = [path.read_bytes() for path in sources]
    output = tmp_path / "site.wacz"
    progress = []
    with output.open("wb") as stream:
        assert write_site_wacz(stream, sources, title="Saved pages", main_url="https://example.com/", progress=progress.append) == 2
    assert progress[0]["bytes"] == 0
    assert progress[-1] == {"bytes": sum(map(len, before)), "total_bytes": sum(map(len, before)), "recordings": 2, "total_recordings": 2}
    with zipfile.ZipFile(output) as bundle, output.open("rb") as stream:
        package_bytes = bundle.read("datapackage.json")
        package = json.loads(package_bytes)
        assert package["profile"] == "multi-wacz-package"
        assert package["mainPageUrl"] == "https://example.com/"
        assert len(package["resources"]) == 2
        for resource, original in zip(package["resources"], before, strict=True):
            member = bundle.getinfo(resource["path"])
            assert member.compress_type == zipfile.ZIP_STORED
            assert bundle.read(member) == original
            assert resource["bytes"] == len(original)
            assert resource["hash"] == f"sha256:{hashlib.sha256(original).hexdigest()}"
            # wabac optimizes the member offset when the central-directory
            # extra field is empty. Its calculation must reach the ZIP bytes.
            stream.seek(member.header_offset)
            header = stream.read(30)
            name_length, extra_length = struct.unpack_from("<HH", header, 26)
            assert bool(member.extra) == bool(extra_length)
            stream.seek(member.header_offset + 30 + name_length + extra_length)
            assert stream.read(4) == b"PK\x03\x04"
        assert json.loads(bundle.read("datapackage-digest.json"))["hash"] == f"sha256:{hashlib.sha256(package_bytes).hexdigest()}"
    assert [path.read_bytes() for path in sources] == before


@pytest.mark.django_db
def test_site_wacz_counts_snapshots_once(tmp_path, snapshot):
    fixtures = Path(__file__).parent / "fixtures"
    sources = [fixtures / "memento/iframetest.wacz", fixtures / "responsive-images/google-drive.wacz"]
    progress = []
    with (tmp_path / "site.wacz").open("wb") as stream:
        write_site_wacz(
            stream,
            sources,
            title=snapshot.title,
            main_url=snapshot.url,
            progress=progress.append,
            snapshot_ids={path.resolve(): str(snapshot.pk) for path in sources},
        )
    assert progress[-1]["recordings"] == 2
    assert next(state for state in progress if state["recordings"] == 1)["snapshots"] == 0
    assert progress[-1]["snapshots"] == progress[-1]["total_snapshots"] == 1
    assert progress[-1]["remaining_snapshots"] == 0


def test_site_wacz_requires_existing_recordings(tmp_path):
    output = tmp_path / "site.wacz"
    with output.open("wb") as stream, pytest.raises(ValueError, match="No WACZ recordings"):
        write_site_wacz(stream, [], title="Empty crawl", main_url="https://example.com/")
    assert output.stat().st_size == 0


def test_site_wacz_checks_limit_before_discovering_later_files(tmp_path):
    source = Path(__file__).parent / "fixtures/memento/iframetest.wacz"
    output = tmp_path / "site.wacz"

    # Even the package metadata exceeds this budget. Reject it before opening
    # recordings, including the later path that is absent on disk.
    with output.open("wb") as stream, pytest.raises(ValueError, match="exceeds.*100 bytes"):
        write_site_wacz(
            stream,
            [source, tmp_path / "missing.wacz"],
            title="Saved pages",
            main_url="https://example.com/",
            max_bytes=100,
        )
    assert output.stat().st_size == 0


@pytest.mark.django_db(transaction=True)
def test_exported_static_assets_use_installed_plugin(cached_abxpkg_lib_dir):
    from archivebox.config.common import get_config
    from archivebox.plugins.discovery import get_plugin_catalog, get_static_asset_bundle, read_static_assets
    from archivebox.tests.conftest import install_real_binary

    plugin = get_plugin_catalog()["archivewebpage"]
    requirement = json.loads((plugin.path / "config.json").read_text())["required_binaries"][0]
    install_real_binary(requirement["name"], binproviders=requirement["binproviders"], overrides=requirement["overrides"])
    config = get_config(overrides={"ABXPKG_LIB_DIR": str(cached_abxpkg_lib_dir)})
    assets = read_static_assets(config, *get_static_asset_bundle("wacz"))
    extension = next((cached_abxpkg_lib_dir / "chromewebstore/extensions").glob("*__archivewebpage"))
    assert assets["_static/ui.js"] == (extension / "ui.js").read_bytes()
    assert len(assets["_static/sw.js"]) > 1000
    assert b"<html" in assets["_static/replay.html"].lower()


@pytest.mark.django_db
def test_capped_site_wacz_start_url_belongs_to_this_part(tmp_path, crawl):
    from io import BytesIO
    from random import Random

    from warcio.archiveiterator import ArchiveIterator
    from warcio.statusandheaders import StatusAndHeaders
    from warcio.warcwriter import WARCWriter

    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.exports.snapshot_exports import write_wacz_site

    urls = ("https://fixture.test/articles/" + "résumé-" * 110, "https://fixture.test/")
    paths = []
    originals = []
    for index, url in enumerate(urls):
        snapshot = Snapshot.objects.create(url=url, crawl=crawl)
        relative = "archivewebpage/archive.wacz"
        path = snapshot.output_dir / relative
        path.parent.mkdir(parents=True)
        warc = BytesIO()
        writer = WARCWriter(warc, gzip=True)
        writer.write_record(
            writer.create_warc_record(
                url,
                "response",
                payload=BytesIO(Random(index).randbytes(9000 + index * 7000)),
                http_headers=StatusAndHeaders("200 OK", [("Content-Type", "application/octet-stream")], protocol="HTTP/1.1"),
                warc_headers_dict={"WARC-Date": "2026-12-17T00:00:00Z"},
            ),
        )
        data = warc.getvalue()
        archive_name = "archive/data.warc.gz"
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as child:
            child.writestr(archive_name, data)
            child.writestr(
                "pages/pages.jsonl",
                '{"format":"json-pages-1.0","id":"pages"}\n' + json.dumps({"url": url, "ts": "2026-12-17T00:00:00Z"}) + "\n",
            )
            child.writestr(
                "indexes/index.cdxj",
                "test,fixture)"
                + url.removeprefix("https://fixture.test")
                + " 20261217000000 "
                + json.dumps({"url": url, "filename": "data.warc.gz", "offset": "0", "length": str(len(data)), "status": "200"})
                + "\n",
            )
            child.writestr(
                "datapackage.json",
                json.dumps({"profile": "data-package", "resources": [{"path": archive_name, "bytes": len(data)}]}),
            )
        original = path.read_bytes()
        ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin="archivewebpage",
            status="succeeded",
            output_str=relative,
            output_files={relative: {"size": len(original)}},
            output_size=len(original),
        )
        paths.append(path.resolve())
        originals.append(original)

    snapshots = list(Snapshot.objects.filter(crawl=crawl).order_by("created_at"))
    limit = len(originals[1]) + 2000
    pending = None
    for index, url in enumerate(urls):
        destination = tmp_path / f"part-{index}"
        destination.mkdir()
        remaining = []
        assert (
            write_wacz_site(
                destination,
                snapshots,
                title="Owned recordings",
                progress=lambda _: None,
                max_bytes=limit,
                pending=pending,
                remaining=remaining,
            )
            == 1
        )
        assert remaining == ([str(paths[1])] if index == 0 else [])
        output = destination / "site.wacz"
        with zipfile.ZipFile(output) as bundle:
            manifest_bytes = bundle.read("datapackage.json")
            package = json.loads(manifest_bytes)
            (resource,) = package["resources"]
            recorded = bundle.read(resource["path"])
            assert recorded == originals[index]
            assert bundle.getinfo(resource["path"]).compress_type == zipfile.ZIP_STORED
            with zipfile.ZipFile(BytesIO(recorded)) as child:
                with child.open("archive/data.warc.gz") as warc_file:
                    assert [entry.rec_headers.get_header("WARC-Target-URI") for entry in ArchiveIterator(warc_file)] == [url]
            assert package["mainPageUrl"] == url
            assert bundle.getinfo("datapackage.json").file_size == len(manifest_bytes)
            assert len(manifest_bytes) + len(recorded) < output.stat().st_size <= limit
        pending = set(remaining)
    # The UTF-8 URL itself does not fit in this much tighter archive. Keep the
    # recording intact rather than overflowing the cap or losing the page.
    tight = tmp_path / "tight"
    tight.mkdir()
    tight_limit = len(originals[0]) + 1300
    assert write_wacz_site(tight, snapshots[:1], title="Tight", progress=lambda _: None, max_bytes=tight_limit) == 1
    tight_output = tight / "site.wacz"
    with zipfile.ZipFile(tight_output) as bundle:
        assert "mainPageUrl" not in json.loads(bundle.read("datapackage.json"))
    assert tight_output.stat().st_size <= tight_limit

    # Replacing that long URL by the included shorter homepage frees metadata
    # bytes in exactly the part where both whole recordings just fit.
    both = tmp_path / "both"
    both.mkdir()
    both_limit = sum(map(len, originals)) + 1700
    assert write_wacz_site(both, snapshots, title="Both", progress=lambda _: None, max_bytes=both_limit) == 2
    both_output = both / "site.wacz"
    with zipfile.ZipFile(both_output) as bundle:
        package = json.loads(bundle.read("datapackage.json"))
        assert package["mainPageUrl"] == urls[1]
        assert [bundle.read(resource["path"]) for resource in package["resources"]] == originals
    assert both_output.stat().st_size <= both_limit
    assert [path.read_bytes() for path in paths] == originals
