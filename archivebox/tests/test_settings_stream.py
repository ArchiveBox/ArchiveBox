from django.http import StreamingHttpResponse
from archivebox.tests import require, async_streaming_content
from zlib import MAX_WBITS, decompressobj

import pytest
from asgiref.sync import async_to_sync
from django.conf import settings as django_settings
from django.db import connection
from django.test import AsyncClient
from django.urls import reverse
from lxml import html

from archivebox.machine.models import Machine
from archivebox.personas.models import Persona
from archivebox.tests.conftest import ADMIN_TEST_HOST, WEB_TEST_HOST


@pytest.mark.django_db
def test_settings_reuses_compiled_plugin_templates(client, admin_user):
    import sys

    from django.template import Engine

    client.force_login(admin_user)
    first = client.get("/add/?url=https://news.ycombinator.com/", HTTP_HOST=ADMIN_TEST_HOST)
    assert first.status_code == 200
    calls = []

    def observe(frame, event, arg):
        if event == "call" and frame.f_code is Engine.from_string.__code__:
            calls.append(frame.f_back.f_code.co_name)

    sys.setprofile(observe)
    try:
        second = client.get("/add/?url=https://github.com/ArchiveBox/ArchiveBox", HTTP_HOST=ADMIN_TEST_HOST)
    finally:
        sys.setprofile(None)
    assert second.status_code == 200
    assert b"https://github.com/ArchiveBox/ArchiveBox" in second.content
    assert settings_grid(first.content) == settings_grid(second.content)
    assert calls == [], calls


def settings_grid(body):
    document = html.fromstring(body)
    return html.tostring(document.get_element_by_id("plugin-settings"), encoding="utf-8")


@pytest.mark.django_db
def test_settings_reuses_unchanged_stock_fields_with_fresh_persona_values(client, admin_user):
    import sys

    from django.template import Template

    client.force_login(admin_user)
    persona = Persona.objects.create(name="SettingsRendering", created_by=admin_user, config={"WGET_TIMEOUT": 71})
    path = f"/add/?persona={persona.name}"
    first = client.get(path, HTTP_HOST=ADMIN_TEST_HOST)
    assert first.status_code == 200
    assert html.fromstring(first.content).get_element_by_id("id_plugin_config__wget__WGET_TIMEOUT").get("value") == "71"
    calls = []

    def observe(frame, event, arg):
        if event == "call" and frame.f_code is getattr(Template, "_render").__code__:
            # Custom widgets may extend the generic field; only an unchanged
            # stock field should avoid rendering. Keep custom context live.
            if frame.f_locals["context"].template.name == "plugins/config_field.html":
                calls.append(frame.f_locals["context"].get("field", {}).get("key"))

    sys.setprofile(observe)
    try:
        second = client.get(path, HTTP_HOST=ADMIN_TEST_HOST)
    finally:
        sys.setprofile(None)
    assert second.status_code == 200
    assert settings_grid(first.content) == settings_grid(second.content)
    assert calls == [], calls

    persona.config = {"WGET_TIMEOUT": 83}
    persona.save(update_fields=["config"])
    changed = client.get(path, HTTP_HOST=ADMIN_TEST_HOST)
    document = html.fromstring(changed.content)
    assert document.get_element_by_id("id_plugin_config__wget__WGET_TIMEOUT").get("value") == "83"
    assert settings_grid(changed.content) != settings_grid(first.content)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("page", ["add", "machine", "persona"])
def test_settings_streaming_preserves_the_complete_form(client, admin_user, page):
    persona = Persona.get_or_create_default()
    machine = Machine.current()
    path = {
        "add": "/add/",
        "machine": reverse("admin:machine_machine_change", args=[machine.pk]),
        "persona": reverse("admin:personas_persona_change", args=[persona.pk]),
    }[page]
    client.force_login(admin_user)
    buffered = client.get(path, HTTP_HOST=ADMIN_TEST_HOST)
    assert buffered.status_code == 200
    assert not buffered.streaming

    browser = AsyncClient()
    browser.cookies.update(client.cookies)
    reading_body = False
    body_queries = []

    def record_query(execute, sql, params, many, context):
        if reading_body:
            body_queries.append(sql)
        return execute(sql, params, many, context)

    async def get_chunks():
        import sys
        from gzip import GzipFile
        from threading import get_ident

        nonlocal reading_body
        response = await browser.request(
            method="GET",
            path=path,
            headers=[(b"host", ADMIN_TEST_HOST.encode()), (b"accept-encoding", b"gzip")],
        )
        assert response.status_code == 200
        assert isinstance(response, StreamingHttpResponse) and response.streaming and response.is_async
        assert response["Content-Encoding"] == "gzip"
        assert "Accept-Encoding" in response["Vary"]
        assert {"private", "no-store"} <= set(response["Cache-Control"].split(", "))
        assert not response.has_header("Content-Length")
        assert response.cookies[django_settings.CSRF_COOKIE_NAME].value
        decoder = decompressobj(16 + MAX_WBITS)
        reading_body = True
        event_loop_thread = get_ident()
        compression_threads = []

        def observe(code, offset, callee, arg0):
            if callee is GzipFile.write:
                compression_threads.append(get_ident())

        tool_id = next(tool for tool in range(6) if sys.monitoring.get_tool(tool) is None)
        sys.monitoring.use_tool_id(tool_id, "ui-compression-thread")
        sys.monitoring.register_callback(tool_id, sys.monitoring.events.CALL, observe)
        sys.monitoring.set_events(tool_id, sys.monitoring.events.CALL)
        try:
            decoded = [decoder.decompress(chunk) async for chunk in async_streaming_content(response)]
        finally:
            sys.monitoring.set_events(tool_id, 0)
            sys.monitoring.register_callback(tool_id, sys.monitoring.events.CALL, None)
            sys.monitoring.free_tool_id(tool_id)
        assert compression_threads and event_loop_thread not in compression_threads
        # The already-rendered grid needs one compression handoff, regardless
        # of its size. Django splits the compressed bytes for network delivery.
        assert len(compression_threads) == 3
        assert decoder.eof
        return [part for part in decoded if part]

    with connection.execute_wrapper(record_query):
        chunks = async_to_sync(get_chunks)()
    assert body_queries == []
    assert b"</head>" in chunks[0]
    assert b'id="plugin-settings"' not in chunks[0]
    if page == "add":
        assert b'id="id_url"' in chunks[0]
    body = b"".join(chunks)
    assert settings_grid(body) == settings_grid(buffered.content)
    assert b"</html>" in body


@pytest.mark.django_db(transaction=True)
def test_add_stream_builds_plugin_choices_only_after_the_url_field(client, admin_user, monkeypatch):
    from archivebox.core.forms import AddLinkForm

    persona = Persona.get_or_create_default()
    persona.config = {**(persona.config or {}), "WGET_ENABLED": False, "SINGLEFILE_ENABLED": True}
    persona.save(update_fields=["config"])
    client.force_login(admin_user)
    buffered = client.get("/add/", HTTP_HOST=ADMIN_TEST_HOST)
    assert buffered.status_code == 200 and not buffered.streaming
    eager_form = buffered.context["form"]

    calls = []
    original = AddLinkForm.build_plugin_groups

    def track(form, *args, **kwargs):
        before = str(form.media)
        result = original(form, *args, **kwargs)
        calls.append((before, str(form.media), form))
        return result

    monkeypatch.setattr(AddLinkForm, "build_plugin_groups", track)
    browser = AsyncClient()
    browser.cookies.update(client.cookies)

    async def read():
        response = await browser.request(method="GET", path="/add/", headers=[(b"host", ADMIN_TEST_HOST.encode())])
        assert response.status_code == 200 and response.streaming
        assert not calls
        body = async_streaming_content(response)
        prefix = await anext(body)
        assert b'id="id_url"' in prefix and b'id="plugin-settings"' not in prefix
        assert not calls
        return prefix + b"".join([chunk async for chunk in body])

    streamed = async_to_sync(read)()
    assert len(calls) == 1
    before, after, deferred_form = calls[0]
    assert before == after == str(eager_form.media)
    assert deferred_form.initial["config"] == eager_form.initial["config"]
    assert settings_grid(streamed) == settings_grid(buffered.content)
    document = html.fromstring(streamed)
    assert not document.xpath('//input[contains(@class, "plugin-section-toggle") and @value="wget"]')[0].get("checked")
    assert document.xpath('//input[contains(@class, "plugin-section-toggle") and @value="singlefile" and @checked]')


@pytest.mark.django_db(transaction=True)
def test_settings_streaming_leaves_timing_custom_templates_and_validation_buffered(client, admin_user, settings):
    Persona.get_or_create_default()
    client.force_login(admin_user)
    browser = AsyncClient()
    browser.cookies.update(client.cookies)
    headers = [(b"host", ADMIN_TEST_HOST.encode())]
    request = async_to_sync(browser.request)

    timed = request(method="GET", path="/add/", headers=[*headers, (b"x-archivebox-admin-timing", b"1")])
    assert timed.status_code == 200 and not timed.streaming
    assert "admin_render;dur=" in timed["Server-Timing"]
    assert b'id="plugin-settings"' in timed.content

    head = request(method="HEAD", path="/add/", headers=[*headers])
    assert head.status_code == 200 and not head.streaming and not head.content

    invalid = request(method="POST", path="/add/", headers=[*headers])
    assert invalid.status_code == 200 and not invalid.streaming
    assert "url" in require(invalid.context_data)["form"].errors

    settings.CUSTOM_TEMPLATES_ENABLED = True
    custom = request(method="GET", path="/add/", headers=[*headers])
    assert custom.status_code == 200 and not custom.streaming
    assert b'id="plugin-settings"' in custom.content


def _snapshot_chunks(browser, path, host):
    body_queries = []
    reading_body = False

    def record_query(execute, sql, params, many, context):
        if reading_body:
            body_queries.append(sql)
        return execute(sql, params, many, context)

    async def read():
        nonlocal reading_body
        response = await browser.request(method="GET", path=path, headers=[(b"host", host.encode())])
        assert response.status_code == 200 and isinstance(response, StreamingHttpResponse) and response.streaming and response.is_async
        reading_body = True
        return [block async for block in async_streaming_content(response)]

    with connection.execute_wrapper(record_query):
        chunks = async_to_sync(read)()
    assert not body_queries
    return chunks


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("folder", [True, False])
def test_video_view_streams_toolbar_before_manifest_query(client, admin_user, crawl, folder):
    from archivebox.core.models import ArchiveResult, Folder, Snapshot

    video = Snapshot.objects.create(crawl=crawl, url="https://archive.org/details/BigBuckBunny_328")
    ArchiveResult.objects.create(snapshot=video, plugin="staticfile", status="succeeded", output_files={"bunny.mp4": {"size": 742012}})
    params = "viewer=vidgrid&q=filetype%3Avideo"
    if folder:
        videos = Folder.objects.create(name="Saved videos", rules={"viewer": "vidgrid"})
        params = f"folder={videos.pk}"
    path = reverse("admin:core_snapshot_changelist")
    client.force_login(admin_user)
    browser = AsyncClient()
    browser.cookies.update(client.cookies)
    manifests = []

    def record(execute, sql, params, many, context):
        if "json_each(" in sql or "jsonb_each(" in sql:
            manifests.append(sql)
        return execute(sql, params, many, context)

    async def read():
        response = await browser.request(
            method="GET",
            path=path,
            query_string=params.encode(),
            headers=[(b"host", ADMIN_TEST_HOST.encode())],
        )
        assert response.status_code == 200 and isinstance(response, StreamingHttpResponse) and response.streaming and response.is_async
        stream = aiter(async_streaming_content(response))
        first = await anext(stream)
        assert b'id="snapshot-view-toggle"' in first and b'id="changelist-search"' in first
        assert not manifests
        return first + b"".join([chunk async for chunk in stream])

    with connection.execute_wrapper(record):
        body = async_to_sync(read)()
    assert manifests
    assert b"bunny.mp4" in body and b'data-page-count="1"' in body
    assert b"csrfmiddlewaretoken" in body and b'data-total="1"' in body


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("grid", [False, True])
def test_snapshot_stream_preserves_native_rows_selection_and_tag_editors(client, admin_user, crawl, grid):
    from archivebox.core.models import Snapshot, Tag

    tag = Tag.objects.create(name="ArchiveBox release notes", created_by=admin_user)
    for i in range(50):
        snapshot = Snapshot.objects.create(
            crawl=crawl,
            url=f"https://github.com/ArchiveBox/ArchiveBox/issues/{i + 1}",
            status=Snapshot.StatusChoices.SEALED,
        )
        if i == 0:
            snapshot.tags.add(tag)
    path = reverse("admin:grid" if grid else "admin:core_snapshot_changelist")
    client.force_login(admin_user)
    # The first request can provision the Machine. Exercise subsequent hits
    # too so a warm page must preserve the same visible batch and selection.
    assert client.get(path, HTTP_HOST=ADMIN_TEST_HOST).status_code == 200
    buffered = client.get(path, HTTP_HOST=ADMIN_TEST_HOST)
    assert buffered.status_code == 200 and not buffered.streaming
    browser = AsyncClient()
    browser.cookies.update(client.cookies)

    chunks = _snapshot_chunks(browser, path, ADMIN_TEST_HOST)
    document = html.fromstring(b"".join(chunks))
    expected = html.fromstring(buffered.content)
    selector = '//section[@class="cards"]/div[@data-snapshot-id]' if grid else '//table[@id="result_list"]/tbody/tr[@data-snapshot-id]'
    expected_rows = expected.xpath(selector)
    expected_ids = [r.attrib["data-snapshot-id"] for r in expected_rows]
    first_ids = [r.attrib["data-snapshot-id"] for r in html.fromstring(chunks[0]).xpath(selector)]
    assert len(expected_ids) == len(set(expected_ids)) == 50
    assert first_ids == expected_ids[:18]
    if grid:
        assert document.xpath('//section[@class="cards"]//span[@class="tag-pill"]')
    else:
        assert html.fromstring(chunks[0]).xpath('//template//span[@class="tag-pill"]')
    rows = document.xpath(selector)
    assert [r.attrib["data-snapshot-id"] for r in rows] == expected_ids
    assert [html.tostring(r, with_tail=False) for r in rows] == [html.tostring(r, with_tail=False) for r in expected_rows]
    assert len({r.xpath('.//input[@name="_selected_action"]/@value')[0] for r in rows}) == len(rows)


@pytest.mark.django_db(transaction=True)
def test_public_index_stream_preserves_rows_and_media(client, crawl):
    from archivebox.core.models import ArchiveResult, Snapshot, Tag

    for i in range(51):
        saved = Snapshot.objects.create(
            crawl=crawl,
            url=f"https://github.com/ArchiveBox/ArchiveBox/issues/{i + 1}",
            status=Snapshot.StatusChoices.SEALED,
            config={"PERMISSIONS": "public"},
        )
        if i == 2:
            # Exercise a deferred row with links that need the request host.
            saved.tags.add(Tag.objects.create(name="ArchiveBox issues"))
            for plugin, path in (("screenshot", "screenshot.png"), ("favicon", "favicon.ico")):
                ArchiveResult.objects.create(
                    snapshot=saved,
                    plugin=plugin,
                    status=ArchiveResult.StatusChoices.SUCCEEDED,
                    output_str=path,
                    output_files={path: {"size": 1024}},
                    output_size=1024,
                )

    path = reverse("public-index")
    buffered = client.get(path, HTTP_HOST=WEB_TEST_HOST)
    assert buffered.status_code == 200 and not buffered.streaming
    browser = AsyncClient()
    chunks = _snapshot_chunks(browser, path, WEB_TEST_HOST)
    selector = '//table[@id="table-bookmarks"]/tbody/tr[@data-snapshot-id]'
    expected = html.fromstring(buffered.content).xpath(selector)
    assert len(expected) == 50
    assert [row.get("data-snapshot-id") for row in html.fromstring(chunks[0]).xpath(selector)] == [
        row.get("data-snapshot-id") for row in expected[:18]
    ]
    assert b"ArchiveBox issues" in chunks[1] and b"_card/" in chunks[1] and b"favicon.ico" in chunks[1]
    actual = html.fromstring(b"".join(chunks)).xpath(selector)
    assert [html.tostring(row, with_tail=False) for row in actual] == [html.tostring(row, with_tail=False) for row in expected]

    last_page = async_to_sync(browser.request)(method="GET", path=path, headers=[(b"host", WEB_TEST_HOST.encode())], query_string=b"page=2")
    assert last_page.status_code == 200 and not last_page.streaming
    assert len(html.fromstring(last_page.content).xpath(selector)) == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("page", ["machine", "persona"])
def test_settings_stream_finishes_after_releasing_its_request_slot(initialized_archive, client, admin_user, page):
    import asyncio
    from threading import Event

    from asgiref.testing import ApplicationCommunicator
    from django.core.signals import request_finished

    from archivebox.core.asgi import ArchiveBoxASGIHandler
    from archivebox.core.replay_admission import ReplayAdmission
    from archivebox.tests.test_replay_phase_timing import exchange

    machine = Machine.current()
    persona = Persona.get_or_create_default()
    path = {
        "machine": reverse("admin:machine_machine_change", args=[machine.pk]),
        "persona": reverse("admin:personas_persona_change", args=[persona.pk]),
    }[page]
    client.force_login(admin_user)
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [
            (b"host", ADMIN_TEST_HOST.encode()),
            (b"cookie", "; ".join(f"{name}={cookie.value}" for name, cookie in client.cookies.items()).encode()),
            (b"accept-encoding", b"gzip"),
        ],
        "server": ("127.0.0.1", 5797),
        "client": ("127.0.0.1", 12345),
    }

    async def run():
        app = ReplayAdmission(ArchiveBoxASGIHandler(), max_active=2)
        loop = asyncio.get_running_loop()
        cleanup = asyncio.Event()
        release = Event()

        def hold_cleanup(**_kwargs):
            loop.call_soon_threadsafe(cleanup.set)
            assert release.wait(5)

        request_finished.connect(hold_cleanup, sender=ArchiveBoxASGIHandler)
        request = ApplicationCommunicator(app, scope)
        try:
            await request.send_input({"type": "http.request", "body": b"", "more_body": False})
            await asyncio.wait_for(cleanup.wait(), 5)
            start = await request.receive_output()
            assert start["status"] == 200
            assert dict(start["headers"])[b"Content-Encoding"] == b"gzip"
            chunks = []
            while not request.output_queue.empty():
                chunk = request.output_queue.get_nowait()
                assert chunk.get("more_body", False), "The browser saw the form finish while its ordinary slot was held"
                chunks.append(chunk["body"])
            assert app.active == 1
            assert (await exchange(app, scope))[0]["status"] == 429
        finally:
            release.set()
            request_finished.disconnect(hold_cleanup, sender=ArchiveBoxASGIHandler)
            await request.wait(timeout=5)

        end = await request.receive_output()
        assert not end.get("more_body")
        assert app.active == 0
        decoder = decompressobj(16 + MAX_WBITS)
        body = decoder.decompress(b"".join([*chunks, end.get("body", b"")]))
        assert decoder.eof
        assert b'id="plugin-settings"' in body and b"</html>" in body
        assert (await exchange(app, scope))[0]["status"] == 200

    asyncio.run(run())
