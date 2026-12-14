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
        assert response.streaming and response.is_async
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
            decoded = [decoder.decompress(chunk) async for chunk in response.streaming_content]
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
    assert "url" in invalid.context_data["form"].errors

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
        assert response.status_code == 200 and response.streaming and response.is_async
        reading_body = True
        return [block async for block in response.streaming_content]

    with connection.execute_wrapper(record_query):
        chunks = async_to_sync(read)()
    assert not body_queries
    return chunks


@pytest.mark.django_db(transaction=True)
def test_snapshot_stream_preserves_native_rows_selection_and_tag_editors(client, admin_user, crawl):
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
    path = reverse("admin:core_snapshot_changelist")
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
    selector = '//table[@id="result_list"]/tbody/tr[@data-snapshot-id]'
    expected_rows = expected.xpath(selector)
    expected_ids = [r.attrib["data-snapshot-id"] for r in expected_rows]
    first_ids = [r.attrib["data-snapshot-id"] for r in html.fromstring(chunks[0]).xpath(selector)]
    assert len(expected_ids) == len(set(expected_ids)) == 50
    assert first_ids == expected_ids[:18]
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
