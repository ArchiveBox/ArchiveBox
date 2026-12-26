"""Full plugin viewers load only the sibling manifests they render."""

import pytest
from django.db import connection
from django.template import Context
from django.test.utils import CaptureQueriesContext
from django.utils.html import escapejs

from archivebox.core.models import ArchiveResult
from archivebox.core.templatetags.core_tags import plugin_full

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize(
    ("plugin", "source"),
    [
        ("gallerydl", "gallerydl"),
        ("git", "wget"),
        ("liteparse", "wget"),
        ("responses", "responses"),
        ("seo", "favicon"),
        ("ytdlp", "ytdlp"),
    ],
)
def test_full_viewer_selects_only_needed_manifests(snapshot, plugin, source):
    results = {}
    for name in (
        "gallerydl",
        "git",
        "dom",
        "singlefile",
        "liteparse",
        "wget",
        "staticfile",
        "papersdl",
        "responses",
        "seo",
        "favicon",
        "ytdlp",
        "archivewebpage",
    ):
        results[name] = ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin=name,
            status="succeeded",
            output_str="index.html",
            output_files={
                f"{name}/asset-{index}.html": {"size": index, "mimetype": "text/html", "root_relative": True} for index in range(128)
            },
        )
    with CaptureQueriesContext(connection) as queries:
        rendered = plugin_full(Context({}), results[plugin])
    manifest_queries = [query["sql"] for query in queries if '"core_archiveresult"' in query["sql"] and '"output_files"' in query["sql"]]
    if plugin in {"gallerydl", "liteparse", "responses"}:
        # Opening a directory loads the real listing, never a second copy
        # of the complete snapshot manifest in the card document.
        assert not manifest_queries
        assert "layout=grid" in rendered
        assert f"/{plugin}/" in rendered
        assert "asset-127.html" not in rendered
        return
    assert len(manifest_queries) == 1, manifest_queries
    assert '"plugin" IN (' in manifest_queries[0]
    assert '"output_str"' not in manifest_queries[0].split(" FROM ")[0]
    assert escapejs(f"{source}/asset-127.html") in rendered
    assert escapejs("archivewebpage/asset-") not in rendered


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("mode", ["safe-onedomain-nojsreplay", "safe-subdomains-fullreplay"])
def test_full_viewers_render_saved_sibling_files(snapshot, live_server, browser_runtime, mode):
    import json
    from pathlib import Path
    from urllib.parse import urlsplit

    from playwright.sync_api import expect, sync_playwright

    from archivebox.core.routes_util import build_snapshot_url
    from archivebox.machine.models import Machine

    port = urlsplit(live_server.url).port
    machine = Machine.current()
    machine.config = {**machine.config, "BASE_URL": f"http://archivebox.localhost:{port}", "SERVER_SECURITY_MODE": mode, "UI_THEME": "dark"}
    machine.save(update_fields=["config"])
    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    image = (Path(__file__).parents[2] / "publicsite/assets/social-card.png").read_bytes()
    image_width = int.from_bytes(image[16:20], "big")  # PNG IHDR width
    source_name = "capture-source-" * 8 + ".png"
    # These literal title characters must survive JSON, HTML and DOM rendering.
    caption = ' & "quoted" <metadata-marker>'
    outputs = {
        "gallerydl": {"example.png": image},
        "responses": {
            f"all/{source_name}": image,
            "index.jsonl": json.dumps({"path": f"all/{source_name}", "url": f"https://example.com/{source_name}"}).encode(),
        },
        # The hook truncates output stems to 96 characters, losing the original
        # extension. File-type filters must use the resolved source metadata.
        "liteparse": {f"{source_name[:96]}.txt": f"<!-- source: {source_name} -->\nArchived image transcription".encode()},
        "seo": {
            "seo.json": json.dumps(
                {"url": "https://example.com/", "og:title": "Saved social title" + caption, "og:description": "Saved social description"},
            ).encode(),
        },
        "favicon": {"favicon.png": image},
        "git": {"README.md": b"# Saved repository\n\nRepository contents."},
        "wget": {
            "index.html": b'<html><head><meta name="description" content="Saved repository description"></head><body>Repository</body></html>',
        },
        "ytdlp": {"clip.info.json": json.dumps({"title": "Saved media title" + caption, "uploader": "Saved creator"}).encode()},
    }
    for plugin, files in outputs.items():
        metadata = {}
        for name, content in files.items():
            path = snapshot.output_dir / plugin / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
            metadata[name] = {"size": len(content), "mimetype": "image/png" if name.endswith(".png") else "text/plain"}
        ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin=plugin,
            status="succeeded",
            output_str=next(iter(files)),
            output_files=metadata,
        )
    origin = build_snapshot_url(str(snapshot.pk), "").rstrip("/")
    errors = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=["--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
        )
        page = browser.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        for plugin in ("gallerydl", "responses", "liteparse", "seo", "git", "ytdlp"):
            response = page.goto(f"{origin}/{plugin}/{next(iter(outputs[plugin]))}?preview=1")
            assert response is not None
            assert response.status == 200
            if plugin in {"gallerydl", "responses", "liteparse"}:
                expect(page.get_by_role("button", name="Icon grid")).to_have_attribute("aria-pressed", "true")
                expect(page.locator("#gallery .tile")).to_have_count(1)
                expect(page.locator("#gallery img")).to_have_js_property("naturalWidth", image_width)
                if plugin == "gallerydl":
                    page.locator("#gallery .tile > a").click()
                    expect(page.locator("#preview")).to_be_visible()
                    expect(page.locator("#filename")).to_have_text("example.png")
                    expect(page.get_by_role("button", name="Split view")).to_have_attribute("aria-pressed", "true")
                    page.frame_locator("#content iframe").locator("img").wait_for()
                    page.get_by_role("button", name="List view").click()
                    expect(page.locator("#preview")).to_be_hidden()
                    expect(page.locator(".directory-list")).to_be_visible()
                    page.get_by_role("button", name="Split view").click()
                    expect(page.locator("#filename")).to_have_text("example.png")
                    page.get_by_role("button", name="Icon grid").click()
                    page.locator("#search").fill("missing")
                    expect(page.locator("#gallery .tile:visible")).to_have_count(0)
                    page.locator("#search").fill("example")
                    expect(page.locator("#gallery .tile:visible")).to_have_count(1)
                elif plugin == "responses":
                    expect(page.locator("#gallery .source-url")).to_have_attribute("title", f"https://example.com/{source_name}")
                elif plugin == "liteparse":
                    expect(page.locator(".text-preview")).to_have_text("Archived image transcription")
                    page.get_by_role("button", name="Images 1", exact=True).click()
                    expect(page.locator("#gallery .tile:visible")).to_have_count(1)
                    page.get_by_role("button", name="Documents 0", exact=True).click()
                    expect(page.locator("#gallery .tile:visible")).to_have_count(0)
                    expect(page.locator("#empty")).to_be_visible()
                    page.get_by_role("button", name="All 1", exact=True).click()
                    expect(page.locator("#gallery .tile:visible")).to_have_count(1)
                    expect(page.locator("#empty")).to_be_hidden()
            elif plugin == "seo":
                expect(page.locator(".social")).to_have_css("background-color", "rgb(30, 30, 30)")
                expect(page.locator(".link-copy")).to_contain_text("Saved social title" + caption)
                expect(page.locator("metadata-marker")).to_have_count(0)
                expect(page.locator(".site-icon")).to_have_js_property("naturalWidth", image_width)
            elif plugin == "git":
                expect(page.locator("body")).to_have_css("background-color", "rgb(30, 30, 30)")
                expect(page.frame_locator("#readme iframe").locator("body")).to_have_css("background-color", "rgb(30, 30, 30)")
                listing = page.frame_locator("#repository-archive iframe")
                expect(listing.locator("#entries")).to_contain_text("README.md")
                listing.get_by_role("button", name="Icon grid").click()
                expect(listing.locator("#gallery .tile")).to_have_count(1)
                listing.get_by_role("button", name="Split view").click()
                expect(listing.locator("#filename")).to_have_text("README.md")
                expect(page.locator("#description")).to_have_text("Saved repository description")
                expect(page.locator("#readme iframe").content_frame.locator("body")).to_contain_text("Saved repository")
            else:
                expect(page.locator(".queue")).to_have_css("background-color", "rgb(30, 30, 30)")
                expect(page.locator("#title")).to_have_css("color", "rgb(244, 240, 230)")
                expect(page.locator("#title")).to_have_text("Saved media title" + caption)
                expect(page.locator("metadata-marker")).to_have_count(0)
                expect(page.locator("#byline")).to_contain_text("Saved creator")
                expect(page.locator("#count")).to_contain_text("1 item")
                expect(page.locator(".queue")).to_be_hidden()
                assert page.locator("main").evaluate(
                    "el => el.firstElementChild.clientWidth === el.clientWidth - 2 * parseFloat(getComputedStyle(el).paddingLeft)",
                )
                expect(page.locator(".queue-head")).not_to_contain_text("In this archive")
            assert errors == [], (plugin, errors)
        browser.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("exact_media", [False, True])
def test_ytdlp_viewer_pairs_trimmed_media_with_metadata(snapshot, live_server, browser_runtime, exact_media):
    import json
    import wave
    from urllib.parse import urlsplit

    from playwright.sync_api import expect, sync_playwright

    from archivebox.core.routes_util import get_snapshot_host
    from archivebox.machine.models import Machine

    machine = Machine.current()
    machine.config = {**machine.config, "BASE_URL": f"http://archivebox.localhost:{urlsplit(live_server.url).port}"}
    machine.save(update_fields=["config"])
    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    output_dir = snapshot.output_dir / "ytdlp"
    output_dir.mkdir(parents=True, exist_ok=True)
    # Real yt-dlp --trim-filenames joins the last two suffixes, dropping the
    # empty component before media extensions but preserving it for .info.json.
    # This same shape separated a saved X video's metadata from its playable file.
    with wave.open(str(output_dir / "clip...wav"), "wb") as audio:
        audio.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        audio.writeframes(b"\x00\x00" * 8000)
    if exact_media:
        (output_dir / "clip....wav").write_bytes((output_dir / "clip...wav").read_bytes())
    metadata = {"title": "Saved media title", "uploader": "Saved creator", "duration": 1, "asr": 8000, "acodec": "pcm_s16le"}
    if exact_media:
        metadata["playlist_title"] = "Saved playlist"
    (output_dir / "clip....info.json").write_text(json.dumps(metadata))
    (output_dir / "clip...description").write_text("Saved media description")
    (output_dir / "clip...en.vtt").write_text("WEBVTT\n\n00:00.000 --> 00:01.000\nSaved subtitle\n")
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="ytdlp",
        status="succeeded",
        output_str="clip...wav",
        output_files={path.name: {"size": path.stat().st_size} for path in output_dir.iterdir()},
    )
    origin = f"http://{get_snapshot_host(snapshot.archive_path_from_db)}"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=["--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
        )
        page = browser.new_page(viewport={"width": 360, "height": 720})
        response = page.goto(f"{origin}/ytdlp/clip...wav?preview=1")
        assert response is not None
        assert response.status == 200
        expect(page.locator("#count")).to_have_text("2 items · 2 playable · 0:01" if exact_media else "1 item · 1 playable · 0:01")
        expect(page.locator(".queue-head")).not_to_contain_text("In this archive")
        expect(page.locator("#position")).to_contain_text("Now selected")
        # An audio file without cover art needs room for its controls only.
        assert page.locator("#stage").evaluate("stage => stage.clientHeight") < 120
        if exact_media:
            expect(page.locator(".queue")).to_be_visible()
            expect(page.locator("#playlist-name")).to_have_text("Saved playlist")
            expect(page.locator("#title")).to_have_text("clip...wav")
            expect(page.locator("#byline")).to_contain_text("Unknown creator")
            page.locator("#queue .item").filter(has_text="Saved media title").click()
        expect(page.locator("#title")).to_have_text("Saved media title")
        expect(page.locator("#byline")).to_contain_text("Saved creator")
        # The header links need visible labels even at phone widths.
        expect(page.locator("#files span")).to_be_visible()
        expect(page.locator("#files")).to_have_text("All files")
        expect(page.locator("#raw span")).to_be_visible()
        expect(page.locator("#raw")).to_have_text("Raw file")
        assert page.locator("#raw").get_attribute("href") == page.locator("#download").get_attribute("href")
        expect(page.locator("#download")).to_have_text("")
        expect(page.locator("#download svg")).to_be_visible()
        expect(page.locator("#metadata summary")).to_have_text("[JSON]")
        expect(page.locator("#json-link")).not_to_be_visible()
        expect(page.locator("#details dt")).to_have_text(["File", "Audio"])
        expect(page.locator("#details dd").last.locator("span")).to_have_text(["pcm_s16le", "8,000 Hz"])
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        if exact_media:
            expect(page.locator("#description")).to_have_text("No description saved.")
            expect(page.locator("#description")).to_be_hidden()
            # The transcript belongs to the selected track, not the whole playlist.
            subtitles = page.locator(".card").filter(has=page.locator("#transcript"))
            expect(subtitles).to_be_hidden()
            page.locator("#queue .item").filter(has_text="clip...wav").click()
            page.get_by_text("Transcript", exact=True).click()
            expect(page.locator("#transcript")).to_contain_text("Saved subtitle")
            page.locator("#queue .item").filter(has_text="Saved media title").click()
            expect(subtitles).to_be_hidden()
        else:
            expect(page.locator(".queue")).to_be_hidden()
            expect(page.locator("#description")).to_have_text("Saved media description")
            expect(page.locator("#description")).to_be_visible()
            expect(page.locator("#language option")).to_have_text("en.vtt")
            expect(page.locator("#transcript")).not_to_be_visible()
            page.get_by_text("Transcript", exact=True).click()
            expect(page.locator("#transcript")).to_be_visible()
            expect(page.locator("#language")).not_to_be_visible()
            expect(page.locator("#subtitle-download")).to_be_visible()
            expect(page.locator("#transcript")).to_contain_text("Saved subtitle")
        page.locator("#metadata summary").click()
        expect(page.locator("#json")).to_contain_text("pcm_s16le")
        expect(page.locator("#json")).to_be_visible()
        expect(page.locator("#json-link")).to_be_visible()
        # Long transcripts and metadata scroll beneath the mobile controls.
        page.set_viewport_size({"width": 360, "height": 480})
        page.evaluate("scrollTo(0, document.documentElement.scrollHeight)")
        assert page.locator("audio").evaluate("el => el.getBoundingClientRect().bottom === innerHeight")
        last_element = "#queue" if exact_media else "#metadata"
        assert page.locator(last_element).evaluate(
            "el => el.getBoundingClientRect().bottom <= document.querySelector('audio').getBoundingClientRect().top",
        )
        page.locator("audio").evaluate("audio => audio.play()")
        page.wait_for_function("document.querySelector('audio').currentTime > 0")
        browser.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("suffix", [".mp4", ".mp4.part"])
def test_files_streams_media_with_byte_ranges(snapshot, live_server, browser_runtime, suffix):
    from pathlib import Path
    from shutil import which
    from urllib.parse import urlsplit

    from playwright.sync_api import expect, sync_playwright

    from archivebox.core.routes_util import get_snapshot_host
    from archivebox.core.templatetags.core_tags import _list_media_files
    from archivebox.machine.models import Machine

    machine = Machine.current()
    machine.config = {**machine.config, "BASE_URL": f"http://archivebox.localhost:{urlsplit(live_server.url).port}"}
    machine.save(update_fields=["config"])
    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    # This fast-start MP4 keeps its playback index before the frames, so its
    # first half is playable even when yt-dlp stops before the download ends.
    data = (Path(__file__).parents[2] / "publicsite/assets/archivebox.mp4").read_bytes()
    interrupted = suffix.endswith(".part")
    if interrupted:
        data = data[: len(data) // 2]
    folder = snapshot.output_dir / "ytdlp"
    folder.mkdir(parents=True, exist_ok=True)
    video = folder / f"archivebox{suffix}"
    video.write_bytes(data)
    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="ytdlp",
        status="failed" if interrupted else "succeeded",
        output_str="yt-dlp interrupted" if interrupted else video.name,
        output_files={video.name: {"size": len(data)}},
    )
    origin = f"http://{get_snapshot_host(snapshot.archive_path_from_db)}"
    url = f"{origin}/ytdlp/{video.name}?raw=1"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            # The bundled MP4 uses H.264 and AAC. Hosted Linux includes both
            # Chrome and a Chromium build that can lack these codecs.
            executable_path=which("google-chrome") or str(browser_runtime["chrome_binary"]),
            args=["--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
        )
        page = browser.new_page()
        assert page.evaluate("""document.createElement('video').canPlayType('video/mp4; codecs="avc1.64001E, mp4a.40.2"')"""), (
            browser.version
        )
        response = page.goto(f"{origin}/ytdlp/?files=1")
        assert response and response.status == 200
        row = page.locator("tr.directory-entry").filter(has_text=video.name)
        expect(row.locator(".entry-type")).to_have_text("video/mp4")
        with page.expect_response(lambda r: r.url == url and r.status == 206):
            row.locator("a.entry").click()
        player = page.locator("#content video")
        assert player.evaluate("el => el.src") == url
        player.evaluate("el => { el.muted = true; return el.play(); }")
        page.wait_for_function("document.querySelector('video').currentTime > 0.1")
        assert page.evaluate(
            """async url => {
            const response = await fetch(url, {headers: {Range: "bytes=16-31"}});
            return [response.status, response.headers.get("Content-Type"), response.headers.get("Content-Range"),
                    Array.from(new Uint8Array(await response.arrayBuffer()))];
        }""",
            url,
        ) == [206, "video/mp4", f"bytes 16-31/{len(data)}", list(data[16:32])]
        browser.close()
    (saved,) = _list_media_files(result)
    assert saved["is_video"] and saved["is_browser_playable"]
    result.refresh_from_db()
    assert result.status == ("failed" if interrupted else "succeeded")
    assert video.read_bytes() == data


@pytest.mark.django_db(transaction=True)
def test_raw_package_download_preserves_compressed_bytes(snapshot, live_server):
    import tarfile
    from pathlib import Path
    from urllib.parse import urlsplit

    from archivebox.core.routes_util import get_snapshot_host
    from archivebox.machine.models import Machine
    from archivebox.tests.conftest import localhost_session

    port = urlsplit(live_server.url).port
    machine = Machine.current()
    machine.config = {**machine.config, "BASE_URL": f"http://archivebox.localhost:{port}"}
    machine.save(update_fields=["config"])
    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    folder = snapshot.output_dir / "packageregistry"
    folder.mkdir(parents=True, exist_ok=True)
    package = folder / "archivebox.tar.gz"
    with tarfile.open(package, "w:gz") as archive:
        archive.add(Path(__file__).parents[2] / "pyproject.toml", arcname="pyproject.toml")
    data = package.read_bytes()
    url = f"http://{get_snapshot_host(snapshot.archive_path_from_db)}/packageregistry/{package.name}?raw=1"
    with localhost_session() as session:
        response = session.get(url)
        assert response.status_code == 200
        assert "Content-Encoding" not in response.headers
        assert response.content == data
        partial = session.get(url, headers={"Range": "bytes=0-31"})
        assert partial.status_code == 206
        assert partial.content == data[:32]
        # A bounded thumbnail read can legitimately exceed a small file.
        prefix = session.get(url, headers={"Range": "bytes=0-4194303"})
        assert prefix.status_code == 206 and prefix.content == data
        assert prefix.headers["Content-Range"] == f"bytes 0-{len(data) - 1}/{len(data)}"
        past_end = session.get(url, headers={"Range": f"bytes={len(data)}-"})
        assert past_end.status_code == 416
