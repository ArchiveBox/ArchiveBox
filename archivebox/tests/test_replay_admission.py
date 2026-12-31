from archivebox.tests import require
from inspect import unwrap
import asyncio
import gzip
import json
import logging
import re
import sys
from datetime import timedelta
from unittest import TestCase
from urllib.parse import urlsplit

import httpx
import pytest
from asgiref.testing import ApplicationCommunicator
from django.conf import settings
from django.core.handlers.asgi import ASGIHandler
from django.templatetags.static import static
from django.utils import timezone

from archivebox.api.models import APIToken
from archivebox.core.replay_admission import ReplayAdmission
from archivebox.core.routes_util import get_admin_base_url, get_api_base_url
from archivebox.crawls.models import Crawl
from archivebox.personas.models import Persona
from archivebox.tests.test_replay_phase_timing import exchange, replay_scope
from archivebox.workers.request_activity import request_stats
from archivebox.workers.resource_admission import ResourceAdmission

pytestmark = pytest.mark.django_db(transaction=True)


def _after_response_message(application, observe):
    async def observed_application(scope, receive, send):
        async def observed_send(message):
            await send(message)
            observe(message)

        return await application(scope, receive, observed_send)

    return observed_application


def test_idle_http_requests_are_not_evidence_of_cpu_overload(snapshot, monkeypatch):
    from archivebox.workers import resource_admission as resources

    # The requests are waiting on clients; unrelated host activity must not supply the pressure in this test.
    admission = ResourceAdmission()
    monkeypatch.setattr(admission, "resource_pressure", lambda: None)
    monkeypatch.setattr(admission, "http_memory_headroom", lambda **_kwargs: 3 * 1024**3)
    monkeypatch.setattr(resources, "resource_admission", admission)
    scope = replay_scope(snapshot)

    async def run():
        app = ReplayAdmission(ASGIHandler())
        assert require(app.resource_sample)["pressure"] is None, app.resource_sample
        assert app.max_active is None
        # These are real ASGI requests waiting for client bodies, not CPU work.
        # Their count must not prevent a ready request from using idle capacity.
        occupied = [ApplicationCommunicator(app, scope) for _ in range(64)]
        try:
            for client in occupied:
                assert not client.future.done()
            await asyncio.sleep(0)
            assert app.active == 64
            response = await exchange(app, scope)
            assert response[0]["status"] == 200
            assert app.active == 64
        finally:
            for client in occupied:
                await client.send_input({"type": "http.disconnect"})
            await asyncio.gather(*(client.wait(timeout=5) for client in occupied))
        assert app.active == 0

    asyncio.run(run())


@pytest.mark.parametrize("initial_limit", [2, 8, None])
def test_buffered_redirect_releases_its_slot_before_the_client_can_follow_it(snapshot, initialized_archive, initial_limit):
    from contextvars import ContextVar
    from threading import Event

    from django.core.signals import request_finished, request_started
    from django.test import override_settings

    from archivebox.core.asgi import ArchiveBoxASGIHandler

    scope = {
        **replay_scope(snapshot),
        "scheme": "http",
        "path": "/",
        "raw_path": b"/",
        "query_string": b"",
        "headers": [(b"host", b"archivebox.localhost")],
    }

    async def run():
        request_context = ContextVar("request_context", default=None)
        handler = ArchiveBoxASGIHandler()

        async def with_request_context(scope, receive, send):
            token = request_context.set(scope)
            try:
                return await handler(scope, receive, send)
            finally:
                request_context.reset(token)

        app = ReplayAdmission(with_request_context, max_active=2)
        app.max_active = initial_limit
        loop = asyncio.get_running_loop()
        entered_request = asyncio.Event()
        send_response = Event()
        entered_cleanup = asyncio.Event()
        finish_cleanup = Event()

        def wait_during_request(**_kwargs):
            loop.call_soon_threadsafe(entered_request.set)
            assert send_response.wait(5)

        def wait_during_cleanup(**_kwargs):
            loop.call_soon_threadsafe(entered_cleanup.set)
            assert finish_cleanup.wait(5)

        request_started.connect(wait_during_request, sender=ArchiveBoxASGIHandler)
        request_finished.connect(wait_during_cleanup, sender=ArchiveBoxASGIHandler)
        client = ApplicationCommunicator(app, scope)
        try:
            await client.send_input({"type": "http.request", "body": b"", "more_body": False})
            await asyncio.wait_for(entered_request.wait(), 5)
            assert app.active == 1
            # A fresh resource sample can reduce capacity while the view runs.
            app.max_active = 2
            send_response.set()
            await asyncio.wait_for(entered_cleanup.wait(), 5)
            assert client.output_queue.empty()
            assert app.active == 1
            assert (await exchange(app, scope))[0]["status"] == 429
        finally:
            send_response.set()
            finish_cleanup.set()
            request_started.disconnect(wait_during_request, sender=ArchiveBoxASGIHandler)
            request_finished.disconnect(wait_during_cleanup, sender=ArchiveBoxASGIHandler)
            await client.wait(timeout=5)

        redirect = await client.receive_output()
        assert redirect["status"] == 302
        assert (await client.receive_output())["body"] == b""
        assert app.active == 0
        assert (await exchange(app, scope))[0]["status"] == 302

        incoming = asyncio.Queue()
        await incoming.put({"type": "http.request", "body": b"", "more_body": False})

        async def disconnected(message):
            assert message["status"] == 302 and app.active == 0
            assert require(request_context.get())["path"] == scope["path"]
            raise BrokenPipeError

        with pytest.raises(BrokenPipeError):
            await app(scope, incoming.get, disconnected)
        assert request_context.get() is None
        assert app.active == 0
        assert (await exchange(app, scope))[0]["status"] == 302

    with override_settings(BASE_URL="http://archivebox.localhost", PUBLIC_INDEX=True):
        asyncio.run(run())


def test_fixed_public_page_sends_last_chunk_after_releasing_its_slot(snapshot, initialized_archive):
    from threading import Event

    from django.core.signals import request_finished
    from django.test import override_settings

    from archivebox.core.asgi import ArchiveBoxASGIHandler
    from archivebox.core.models import Snapshot
    from archivebox.core.replay_admission import MAX_DEFERRED_RESPONSE_BYTES

    snapshot.url = "https://archivebox.io/screenshots/"
    snapshot.title = "ArchiveBox Screenshots"
    snapshot.status = snapshot.StatusChoices.SEALED
    snapshot.config = {**snapshot.config, "PERMISSIONS": "public"}
    snapshot.save()
    # Single-chunk pages hold even the headers until cleanup. Include enough
    # public rows to exercise early delivery regardless of template size.
    for topic in ("Quickstart", "Install", "Docker", "Configuration", "Usage", "Troubleshooting"):
        Snapshot.objects.create(
            crawl=snapshot.crawl,
            url=f"https://github.com/ArchiveBox/ArchiveBox/wiki/{topic}",
            status=Snapshot.StatusChoices.SEALED,
            config={"PERMISSIONS": "public"},
        )
    path = "/public/"
    scope = {
        **replay_scope(snapshot),
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(b"host", b"archivebox.localhost")],
    }

    async def run():
        app = ReplayAdmission(request_stats.observe(ArchiveBoxASGIHandler()), max_active=2)
        loop = asyncio.get_running_loop()
        cleanup = asyncio.Event()
        finish_cleanup = Event()

        def hold_cleanup(**_kwargs):
            loop.call_soon_threadsafe(cleanup.set)
            assert finish_cleanup.wait(5)

        request_finished.connect(hold_cleanup, sender=ArchiveBoxASGIHandler)
        client = ApplicationCommunicator(app, scope)
        try:
            await client.send_input({"type": "http.request", "body": b"", "more_body": False})
            await asyncio.wait_for(cleanup.wait(), 5)
            assert not client.output_queue.empty(), "Expected a public page larger than one ASGI chunk."
            headers = await client.receive_output()
            assert headers["status"] == 200
            length = int(dict(headers["headers"]).get(b"content-length", 0))
            first = await client.receive_output()
            assert first["more_body"]
            parts = [first["body"]]
            while not client.output_queue.empty():
                chunk = client.output_queue.get_nowait()
                assert chunk["more_body"], "The server completed the page before releasing its slot."
                parts.append(chunk["body"])
            assert app.active == 1
        finally:
            finish_cleanup.set()
            request_finished.disconnect(hold_cleanup, sender=ArchiveBoxASGIHandler)
            await client.wait(timeout=5)

        final = await client.receive_output()
        assert not final.get("more_body")
        assert 0 < len(final["body"]) <= MAX_DEFERRED_RESPONSE_BYTES
        page = b"".join([*parts, final["body"]])
        assert not length or len(page) == length
        assert snapshot.url.encode() in page
        assert not app.active
        assert (await exchange(app, scope))[0]["status"] == 200

    with override_settings(BASE_URL="http://archivebox.localhost", PUBLIC_INDEX=True):
        asyncio.run(run())


@pytest.mark.parametrize("initial_limit", [2, 8, None])
def test_search_results_stream_stays_open_until_its_slot_is_released(snapshot, initialized_archive, initial_limit):
    from threading import Event
    from urllib.parse import urlencode

    from django.core.signals import request_finished
    from django.test import override_settings

    from archivebox.core.asgi import ArchiveBoxASGIHandler

    snapshot.url = "https://docs.python.org/3/library/contextlib.html"
    snapshot.title = "Contextlib library"
    snapshot.status = snapshot.StatusChoices.SEALED
    snapshot.config = {**snapshot.config, "PERMISSIONS": "public"}
    snapshot.save()
    list_path = "/public/"
    stream_path = f"{list_path}search-stream/"
    params = {"q": "contextlib", "search_mode": "meta"}
    list_query = urlencode(params)
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": list_path,
        "raw_path": list_path.encode(),
        "query_string": list_query.encode(),
        "headers": [(b"host", b"archivebox.localhost")],
        "server": ("127.0.0.1", 80),
        "client": ("127.0.0.1", 12345),
    }
    search = {
        **scope,
        "path": stream_path,
        "raw_path": stream_path.encode(),
        "query_string": urlencode({**params, "search_url": f"{list_path}?{list_query}"}).encode(),
        "headers": [
            *scope["headers"],
            (b"x-archivebox-search-fragments", b"1"),
            (b"x-archivebox-search-page", b"first"),
        ],
    }

    async def run():
        def after_headers(message):
            if message["type"] == "http.response.start":
                app.max_active = 2

        handler = _after_response_message(request_stats.observe(ArchiveBoxASGIHandler()), after_headers)
        app = ReplayAdmission(handler, max_active=2)
        app.max_active = initial_limit
        loop = asyncio.get_running_loop()
        entered_cleanup = asyncio.Event()
        finish_cleanup = Event()

        def wait_during_cleanup(**_kwargs):
            loop.call_soon_threadsafe(entered_cleanup.set)
            assert finish_cleanup.wait(5)

        request_finished.connect(wait_during_cleanup, sender=ArchiveBoxASGIHandler)
        client = ApplicationCommunicator(app, search)
        try:
            await client.send_input({"type": "http.request", "body": b"", "more_body": False})
            assert (await client.receive_output())["status"] == 200
            await asyncio.wait_for(entered_cleanup.wait(), 5)
            parts = []
            while not client.output_queue.empty():
                message = client.output_queue.get_nowait()
                assert message["type"] == "http.response.body"
                if not message.get("more_body"):
                    follow = await exchange(app, scope)
                    pytest.fail(f"The response reached EOF during cleanup; the next request returned {follow[0]['status']}.")
                parts.append(message["body"])
            lines = b"".join(parts).splitlines()
            assert [int(line.strip()) for line in lines if line.strip().isdigit()] == [0, 1]
            rows = [json.loads(line.split(b" ", 1)[1]) for line in lines if line.startswith((b"first ", b"rows "))]
            assert [row["done"] for row in rows] == [False, True]
            assert snapshot.url in "".join(row["html"] for row in rows)
            assert app.active == 1
            assert (await exchange(app, scope))[0]["status"] == 429
        finally:
            finish_cleanup.set()
            request_finished.disconnect(wait_during_cleanup, sender=ArchiveBoxASGIHandler)
            await client.wait(timeout=5)

        assert await client.receive_output() == {"type": "http.response.body"}
        assert app.active == 0
        rendered = await exchange(app, scope)
        assert rendered[0]["status"] == 200
        assert snapshot.url.encode() in b"".join(message.get("body", b"") for message in rendered)

    with override_settings(BASE_URL="http://archivebox.localhost", PUBLIC_INDEX=True):
        asyncio.run(run())


def test_deferred_replay_headers_still_time_out_during_cleanup(snapshot, initialized_archive, monkeypatch):
    from threading import Event

    from django.core.signals import request_finished

    from archivebox.core.asgi import ArchiveBoxASGIHandler

    monkeypatch.setattr("archivebox.core.replay_admission._REPLAY_PREHEADER_TIMEOUT_SECONDS", 1.0)
    scope = replay_scope(snapshot)
    path = scope["path"].removesuffix("payload.txt") + "index.html"
    scope.update(path=path, raw_path=path.encode(), query_string=b"")

    async def run():
        app = ReplayAdmission(request_stats.observe(ArchiveBoxASGIHandler()), max_active=2)
        loop = asyncio.get_running_loop()
        entered_cleanup = asyncio.Event()
        finish_cleanup = Event()

        def wait_during_cleanup(**_kwargs):
            loop.call_soon_threadsafe(entered_cleanup.set)
            assert finish_cleanup.wait(5)

        request_finished.connect(wait_during_cleanup, sender=ArchiveBoxASGIHandler)
        client = ApplicationCommunicator(app, scope)
        with TestCase().assertLogs("uvicorn.error", level=logging.INFO) as logs:
            try:
                await client.send_input({"type": "http.request", "body": b"", "more_body": False})
                await asyncio.wait_for(entered_cleanup.wait(), 5)
                assert (await client.receive_output(timeout=3))["status"] == 504
                assert (await client.receive_output())["type"] == "http.response.body"
                assert app.active == 1
            finally:
                finish_cleanup.set()
                request_finished.disconnect(wait_during_cleanup, sender=ArchiveBoxASGIHandler)
                await client.wait(timeout=5)
        assert _outside_timeout_boundary(logs.records)[0] == "buffered_headers"
        assert app.active == 0 and client.output_queue.empty()

    asyncio.run(run())


def _outside_timeout_boundary(records):
    messages = [record.getMessage() for record in records if record.getMessage().startswith("Replay preheader timeout")]
    assert len(messages) == 1
    match = re.fullmatch(
        r"Replay preheader timeout outside a measured operation: stage=([a-z_]+) admission_to_replay_ms=([0-9.]+) callback_late_ms=([0-9.]+) pid=([0-9]+)"
        r" admit_to_schedule_ms=([0-9.]+) admit_to_arm_ms=([0-9.]+)",
        messages[0],
    )
    assert match
    assert float(match[2]) <= float(match[5]) <= float(match[6])
    return match[1], float(match[2]), float(match[3]), float(match[6])


@pytest.mark.parametrize("hold", ["replay_preheaders", "built_no_headers", "late_classification", "result_metadata"])
def test_preheader_timeout_reports_reached_replay_boundary(snapshot, initialized_archive, monkeypatch, hold):
    from threading import Event

    from django.core.signals import request_started

    from archivebox.core import views
    from archivebox.core.asgi import ArchiveBoxASGIHandler

    monkeypatch.setattr("archivebox.core.replay_admission._REPLAY_PREHEADER_TIMEOUT_SECONDS", 1.0)
    scope = replay_scope(snapshot)
    original_build = views._build_snapshot_replay_response
    original_metadata = views._resolve_archiveresult_relpath

    async def run():
        loop = asyncio.get_running_loop()
        classification_waiting, build_waiting = asyncio.Event(), asyncio.Event()
        release_classification, release_build = Event(), Event()
        release_built = asyncio.Event()

        def hold_before_classification(**_kwargs):
            loop.call_soon_threadsafe(classification_waiting.set)
            assert release_classification.wait(5)

        def hold_during_build(*args, **kwargs):
            loop.call_soon_threadsafe(build_waiting.set)
            assert release_build.wait(5)
            return original_build(*args, **kwargs)

        def hold_result_metadata(*args, **kwargs):
            loop.call_soon_threadsafe(build_waiting.set)
            assert release_build.wait(5)
            return original_metadata(*args, **kwargs)

        class Handler(ArchiveBoxASGIHandler):
            async def run_get_response(self, request):
                response = await super().run_get_response(request)
                if hold == "built_no_headers":
                    build_waiting.set()
                    await release_built.wait()
                return response

        if hold == "result_metadata":
            monkeypatch.setattr(views, "_resolve_archiveresult_relpath", hold_result_metadata)
        elif hold != "built_no_headers":
            monkeypatch.setattr(views, "_build_snapshot_replay_response", hold_during_build)
        if hold == "late_classification":
            request_started.connect(hold_before_classification, sender=Handler)
        app = ReplayAdmission(request_stats.observe(Handler()), max_active=2)
        client = ApplicationCommunicator(app, scope)
        with TestCase().assertLogs("uvicorn.error", level=logging.INFO) as logs:
            try:
                await client.send_input({"type": "http.request", "body": b"", "more_body": False})
                if hold == "late_classification":
                    await asyncio.wait_for(classification_waiting.wait(), 5)
                    # The deadline clock is already running but not yet armed.
                    # Schedule one release after it has expired, with the actual
                    # request still blocked before replay classification.
                    elapsed = asyncio.Event()
                    loop.call_later(1.05, elapsed.set)
                    await asyncio.wait_for(elapsed.wait(), 2)
                    assert client.output_queue.empty()
                    release_classification.set()
                await asyncio.wait_for(build_waiting.wait(), 5)
                assert (await client.receive_output(timeout=3))["status"] == 504
                assert (await client.receive_output())["type"] == "http.response.body"
                assert app.active == 1
            finally:
                release_classification.set()
                release_build.set()
                release_built.set()
                request_started.disconnect(hold_before_classification, sender=Handler)
                await client.wait(timeout=5)
        if hold == "result_metadata":
            timeouts = [record.getMessage() for record in logs.records if record.getMessage().startswith("Replay preheader timeout")]
            assert len(timeouts) == 1
            assert timeouts[0].startswith("Replay preheader timeout during replay_result_metadata after ")
            assert not any("private-marker" in record.getMessage() for record in logs.records)
        else:
            stage, classification_ms, callback_late_ms, armed_ms = _outside_timeout_boundary(logs.records)
            assert stage == ("built_no_headers" if hold == "built_no_headers" else "replay_preheaders")
            assert (classification_ms >= 1000) == (hold == "late_classification")
            assert (armed_ms >= 1000) == (hold == "late_classification")
            assert callback_late_ms >= 0
        assert app.active == 0 and client.output_queue.empty()

    asyncio.run(run())


def test_replay_uses_every_unreserved_request_slot(snapshot):
    scope = replay_scope(snapshot)

    async def run():
        app = ReplayAdmission(ASGIHandler(), max_active=5)
        occupied = [ApplicationCommunicator(app, scope) for _ in range(3)]
        try:
            for client in occupied:
                assert not client.future.done()
                await asyncio.sleep(0)
            assert app.active == 3
            # Hold real requests awaiting their bodies, then repeatedly use the
            # remaining slot. A capacity budget must not randomly reject work
            # while that slot is free, regardless of the replay URL's host.
            for _ in range(32):
                response = await exchange(app, scope)
                assert response[0]["status"] == 200
                assert app.active == 3
        finally:
            for client in occupied:
                await client.send_input({"type": "http.disconnect"})
            await asyncio.gather(*(client.wait(timeout=5) for client in occupied))

    asyncio.run(run())


def test_cached_public_assets_remain_available_during_slow_replay(snapshot):
    scope = replay_scope(snapshot)
    asset_path = static("admin.css")
    asset = {**scope, "path": asset_path, "raw_path": asset_path.encode(), "query_string": b""}

    async def run():
        app = ReplayAdmission(ASGIHandler(), max_active=1)
        original = await exchange(app, asset)
        assert original[0]["status"] == 200
        original_body = b"".join(message.get("body", b"") for message in original)
        assert len(original_body) > 1000
        occupied = ApplicationCommunicator(app, scope)
        assert not occupied.future.done()
        await asyncio.sleep(0)
        assert app.active == 1
        try:
            cached = await exchange(app, asset)
            assert cached[0]["status"] == 200
            assert b"".join(message.get("body", b"") for message in cached) == original_body
            head = await exchange(app, {**asset, "method": "HEAD"})
            assert head[0]["status"] == 200
            assert not b"".join(message.get("body", b"") for message in head)
            assert app.active == 1
            # Cold compression and crawler policy still go through the
            # actual Django handlers when ordinary slots are occupied.
            compressed = {**asset, "headers": [*asset["headers"], (b"accept-encoding", b"gzip")]}
            response = await exchange(app, compressed)
            assert response[0]["status"] == 200
            assert {key.lower(): value for key, value in response[0]["headers"]}[b"content-encoding"] == b"gzip"
            assert gzip.decompress(b"".join(message.get("body", b"") for message in response)) == original_body
            bot = {**asset, "headers": [*asset["headers"], (b"user-agent", b"GPTBot/1.0")]}
            assert (await exchange(app, bot))[0]["status"] == 403
            assert app.active == 1 and app.active_static == app.waiting_static == 0
            # Query, range and archive output requests use ordinary
            # admission, not the installed UI asset lane.
            for changed in (
                scope,
                {**asset, "query_string": b"preview=1"},
                {**asset, "headers": [*asset["headers"], (b"range", b"bytes=0-10")]},
            ):
                assert (await exchange(app, changed))[0]["status"] == 429
            assert sum(bucket[1] for bucket in app.recent) == 9
            assert sum(bucket[2] for bucket in app.recent) == 3
        finally:
            await occupied.send_input({"type": "http.disconnect"})
            await occupied.wait(timeout=5)
        bot = {**asset, "headers": [*asset["headers"], (b"user-agent", b"GPTBot/1.0")]}
        assert (await exchange(app, bot))[0]["status"] == 403
        headers = {name.lower(): value for name, value in original[0]["headers"]}
        conditional = {**asset, "headers": [*asset["headers"], (b"if-none-match", headers[b"etag"])]}
        assert (await exchange(app, conditional))[0]["status"] == 304

    asyncio.run(run())


@pytest.mark.parametrize("custom_templates", [False, True], ids=["stock", "custom-templates"])
def test_cold_installed_assets_leave_the_ordinary_slot_free_at_the_ram_reserve(
    snapshot,
    admin_client,
    tmp_path,
    monkeypatch,
    custom_templates,
):
    from django.test import override_settings

    from archivebox.config.constants import CONSTANTS

    template_root = tmp_path / "custom_templates"
    static_dirs = list(settings.STATICFILES_DIRS)
    custom_root = template_root / "static"
    if custom_templates:
        template_root.mkdir()
        monkeypatch.setattr(CONSTANTS, "CUSTOM_TEMPLATES_DIR", template_root)
        static_dirs.insert(0, str(custom_root))

    admin_base = get_admin_base_url()
    session_cookie = admin_client.cookies[settings.SESSION_COOKIE_NAME].value
    scope = replay_scope(snapshot)
    css_path = static("admin/css/login.css")
    js_path = static("setup_wizard.js")
    css = {**scope, "path": css_path, "raw_path": css_path.encode(), "query_string": b""}
    script = {**css, "path": js_path, "raw_path": js_path.encode()}

    async def run():
        app = ReplayAdmission(ASGIHandler(), max_active=2)
        resources = ResourceAdmission()
        resources.http_limit(1, 0)
        app.resource_sample = {**require(resources.http_sample), "memory_headroom_bytes": 0, "pressure_percent": {}, "_io_stalled": False}
        send_started, finish_sending = asyncio.Event(), asyncio.Event()
        incoming, outgoing = asyncio.Queue(), asyncio.Queue()

        async def send(message):
            if message["type"] == "http.response.start":
                send_started.set()
                await finish_sending.wait()
            await outgoing.put(message)

        await incoming.put({"type": "http.request", "body": b"", "more_body": False})
        # Hold a real stylesheet response open to reproduce the request
        # overlap that used to starve both the ordinary page and its assets.
        delivering_stylesheet = asyncio.create_task(app(css, incoming.get, send))
        try:
            await asyncio.wait_for(send_started.wait(), 5)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=admin_base,
                cookies={settings.SESSION_COOKIE_NAME: session_cookie},
            ) as admin:
                personas = await admin.get("/admin/personas/persona/")
                assert personas.status_code == 200
                assert "personas/persona/add/" in personas.text.lower()
                assert app.active == 0 and app.active_static == 1
                js = await exchange(app, script)
                assert js[0]["status"] == 200
                assert b"archivebox-setup-wizard" in b"".join(response.get("body", b"") for response in js)
                if custom_templates:
                    # This worker must honor overrides created after its first
                    # request, without admitting the writable file as installed.
                    custom_root.mkdir()
                    override = custom_root / "setup_wizard.js"
                    override.write_bytes(b"// custom setup wizard\n")
                    asset = app.application.cold_asset_path(script)
                    assert asset is not None
                    assert await app.application.installed_asset_scope(script, *asset) is None
                    custom = await exchange(app, script)
                    assert custom[0]["status"] == 200
                    assert {key.lower(): value for key, value in custom[0]["headers"]}[b"cache-control"] == b"public, no-cache"
                    assert b"".join(response.get("body", b"") for response in custom) == override.read_bytes()

                    override.rename(override.with_suffix(".disabled"))
                    restored = await exchange(app, script)
                    assert restored[0]["status"] == 200
                    assert {key.lower(): value for key, value in restored[0]["headers"]}[b"cache-control"] == b"public, no-cache"
                    assert b"".join(response.get("body", b"") for response in restored) == b"".join(
                        response.get("body", b"") for response in js
                    )
        finally:
            finish_sending.set()
            await asyncio.wait_for(delivering_stylesheet, 5)

        assert (await outgoing.get())["status"] == 200
        assert app.active == app.active_static == app.waiting_static == 0
        assert not app.application.responses

    with override_settings(CUSTOM_TEMPLATES_ENABLED=custom_templates, STATICFILES_DIRS=static_dirs):
        asyncio.run(run())


@pytest.mark.parametrize("current_io_stall_us", [0, 240_000], ids=["recovered", "still-blocked"])
def test_static_admission_distinguishes_recovered_and_live_storage_stalls(
    snapshot,
    admin_client,
    caplog,
    monkeypatch,
    tmp_path,
    current_io_stall_us,
):
    from math import nextafter
    from pathlib import Path
    from types import SimpleNamespace

    from archivebox.workers import resource_admission as resources

    admission = ResourceAdmission()
    leaf = tmp_path / "cgroup"
    leaf.mkdir()
    (leaf / "cpu.max").write_text("300000 100000\n")
    psi = leaf / "io.pressure"
    read_text = Path.read_text

    def sample_file(path, *args, **kwargs):
        if path == Path("/proc/meminfo"):
            return "MemTotal: 65536000 kB\nMemAvailable: 6524808 kB\n"
        if path.is_relative_to("/proc/pressure"):
            raise FileNotFoundError(path)
        return read_text(path, *args, **kwargs)

    # Sampling across a power of two changes the monotonic clock's float
    # precision. The second sample must refresh even at that exact deadline.
    tick = nextafter(127.0, 128.0)
    from django_model_workers import resource_admission as measurements

    monkeypatch.setattr(measurements, "time", SimpleNamespace(monotonic=lambda: tick))
    monkeypatch.setattr(admission, "cgroup_paths", lambda: [leaf])
    monkeypatch.setattr(Path, "read_text", sample_file)
    monkeypatch.setattr(admission, "observe_http_cpu", lambda *_: None)
    # Replay the same rolling pressure after either an idle interval or
    # 12% full-stall time. Only the latter should keep cold assets gated.
    psi.write_text("full avg10=13.08 total=1000000\n")
    assert admission.http_limit(2, 0) == 2
    assert admission.io_stall_diagnostic
    tick += 2
    psi.write_text(f"full avg10=11.43 total={1000000 + current_io_stall_us}\n")
    assert admission.http_limit(2, 0) == 2
    assert require(admission.http_sample)["memory_headroom_bytes"] == 0
    assert bool(admission.io_stall_diagnostic) == bool(current_io_stall_us)

    # The snapshot runner must log the same measured interval it used to
    # defer another capture, without turning a recovered sample into a stall.
    with caplog.at_level(logging.WARNING, logger=resources.__name__):
        slots, reason = admission.task_slot_decision(configured=2, active=1, observed_cost=1)
    capture_warnings = [
        record.getMessage()
        for record in caplog.records
        if record.name == resources.__name__ and record.getMessage().startswith("Capture admission deferred for crawl ")
    ]
    if current_io_stall_us:
        assert (slots, reason) == (0, "io stalls")
        assert len(capture_warnings) == 1
        assert "io_psi_scope=nearest_cgroup io_full_avg10=11.43 io_full_delta_us=240000 io_full_interval_us=2000000" in capture_warnings[0]
    else:
        assert reason is None
        assert not capture_warnings

    admin_base = get_admin_base_url()
    session_name = settings.SESSION_COOKIE_NAME
    session_cookie = admin_client.cookies[session_name].value
    css_path = static("setup_wizard.css")
    css = {**replay_scope(snapshot), "path": css_path, "raw_path": css_path.encode(), "query_string": b""}

    async def run():
        app = ReplayAdmission(ASGIHandler(), max_active=2)
        app.resource_sample = admission.http_sample
        start, end = asyncio.Event(), asyncio.Event()
        requests = asyncio.Queue()
        await requests.put({"type": "http.request", "body": b"", "more_body": False})

        async def send(message):
            if message["type"] == "http.response.start":
                assert message["status"] == 200
                start.set()
                await end.wait()

        css_response = asyncio.create_task(app(css, requests.get, send))
        try:
            await asyncio.wait_for(start.wait(), 5)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=admin_base,
                cookies={session_name: session_cookie},
            ) as admin:
                page = await admin.get("/add/")
                if current_io_stall_us:
                    assert app.active == 1 and app.active_static == 0
                    assert page.status_code == 429
                else:
                    assert page.status_code == 200
                    assert b"Upload" in page.content
                    assert app.active == 0 and app.active_static == 1
        finally:
            end.set()
            await asyncio.wait_for(css_response, 5)

    asyncio.run(run())


@pytest.mark.parametrize("ending", ["disconnect", "cancel", "complete"])
def test_replay_overload_rejects_at_capacity_and_releases_slots(snapshot, ending):
    scope = replay_scope(snapshot)

    async def run():
        app = ReplayAdmission(ASGIHandler(), max_active=1)
        occupied = ApplicationCommunicator(app, scope)
        assert not occupied.future.done()
        await asyncio.sleep(0)
        assert app.active == 1

        for path, host in (
            (scope["path"], scope["headers"][0][1]),
            ("/screenshot/screenshot.png", b"SNAP-0123456789ab.localhost"),
            ("/snapshot/0123456789ab/payload.txt", b"localhost"),
            ("/original/example.org/payload.txt", b"localhost"),
            ("/web/20261126/example.org/0123456789ab/payload.txt", b"localhost"),
        ):
            overloaded = await exchange(app, {**scope, "path": path, "headers": [(b"host", host)]})
            assert overloaded[0]["status"] == 429
            assert (b"cache-control", b"no-store") in overloaded[0]["headers"]
            assert b"HTTP request limit reached" in overloaded[-1]["body"]
        if ending == "cancel":
            occupied.future.cancel()
        elif ending == "disconnect":
            await occupied.send_input({"type": "http.disconnect"})
        else:
            await occupied.send_input({"type": "http.request", "body": b"", "more_body": False})
        await occupied.wait(timeout=5)
        assert app.active == 0
        restored = await exchange(app, scope)
        assert restored[0]["status"] == 200
        assert b"".join(message.get("body", b"") for message in restored) == b"real replay bytes"
        assert app.active == 0
        health_scope = {**scope, "path": "/health/", "raw_path": b"/health/", "query_string": b""}
        assert (await exchange(app, health_scope))[0]["status"] == 200

    asyncio.run(run())


def test_overload_reports_real_activity_and_cached_capacity_without_measurement(snapshot, caplog):
    caplog.set_level(logging.INFO, logger="uvicorn.error")
    scope = replay_scope(snapshot)
    resources = ResourceAdmission()
    limit = resources.http_limit(1, 0)

    async def run():
        app = ReplayAdmission(request_stats.observe(ASGIHandler()), max_active=4)
        app.resource_sample = resources.http_sample
        occupied = [
            ApplicationCommunicator(app, {**scope, "path": path}) for path in ("/admin/core/snapshot/", "/api/v1/core/snapshots", "/add/")
        ]
        try:
            for client in occupied:
                assert not client.future.done()
            await asyncio.sleep(0)
            calls = []

            def profile(frame, event, arg):
                if event == "call" and frame.f_globals.get("__name__") == "django_model_workers.resource_admission":
                    calls.append(frame.f_code.co_name)

            previous = sys.getprofile()
            sys.setprofile(profile)
            try:
                response = await exchange(app, {**scope, "path": "/api/v1/core/snapshots"})
            finally:
                sys.setprofile(previous)
            assert calls == []  # Rejection uses the completed background sample only.
            data = json.loads(response[-1]["body"])
            assert response[0]["status"] == 429
            assert data["active"] == 3 and data["limit"] == 4 and data["ordinary_limit"] == 3
            assert "reserved" in data["detail"]
            assert data["active_requests"] == {"admin": 1, "api": 1, "other": 1}
            assert data["request_stages"] == {"pending": 3}
            assert data["recent"]["received"] == 4 and data["recent"]["rejected"] == 1
            assert data["recent"]["rejected_percent"] == 25
            assert data["resources"]["limit"] == limit
            assert data["resources"]["memory_headroom_bytes"] >= 0
            assert "host_memory_headroom_bytes" not in data["resources"]
            assert "cgroup_memory_headroom_bytes" not in data["resources"]
            assert "_memory_headroom_gaps" not in data["resources"]
            assert data["resources"]["sample_age_seconds"] >= 0
            assert b"private-marker" not in response[-1]["body"]
            html = await exchange(app, {**scope, "headers": [*scope["headers"], (b"accept", b"text/html")]})
            assert (b"content-type", b"text/html; charset=utf-8") in html[0]["headers"]
            assert b"This web worker" in html[-1]["body"]
            assert b"40.0%" in html[-1]["body"]
            head = await exchange(app, {**scope, "method": "HEAD"})
            assert head[-1]["body"] == b""
            assert (b"connection", b"close") in head[0]["headers"]
            rejection_logs = [r.getMessage() for r in caplog.records if r.getMessage().startswith("HTTP request rejected:")]
            assert len(rejection_logs) == 1
            assert "limit=4 active=3" in rejection_logs[0]
            assert "memory_headroom_bytes" in rejection_logs[0]
            assert "host_memory_headroom_bytes" in rejection_logs[0]
            assert "/api/v1/core/snapshots" not in rejection_logs[0]
        finally:
            for client in occupied:
                await client.send_input({"type": "http.disconnect"})
            await asyncio.gather(*(client.wait(timeout=5) for client in occupied))
        assert app.active == 0

    # Uvicorn does not propagate to the root logger. Capture directly on
    # the emitting logger across pytest versions, once per rejection.
    logger = logging.getLogger("uvicorn.error")
    propagates = logger.propagate
    logger.propagate = False
    logger.addHandler(caplog.handler)
    try:
        asyncio.run(run())
    finally:
        logger.removeHandler(caplog.handler)
        logger.propagate = propagates


def test_replay_slot_stays_taken_until_the_real_file_stream_closes(snapshot):
    scope = replay_scope(snapshot)

    async def run():
        app = ReplayAdmission(ASGIHandler(), max_active=1)
        incoming = asyncio.Queue()
        sending, finish = asyncio.Event(), asyncio.Event()

        async def send(message):
            if message["type"] == "http.response.body" and message.get("body"):
                sending.set()
                await finish.wait()

        task = asyncio.create_task(app(scope, incoming.get, send))
        await incoming.put({"type": "http.request", "body": b"", "more_body": False})
        try:
            await asyncio.wait_for(sending.wait(), 5)
            assert (await exchange(app, scope))[0]["status"] == 429
        finally:
            finish.set()
            await asyncio.wait_for(task, 5)
        assert (await exchange(app, scope))[0]["status"] == 200

    asyncio.run(run())


@pytest.mark.parametrize("bounded", (True, False))
@pytest.mark.parametrize("occupied", (0, 5))
def test_real_range_delivery_respects_the_response_completion_bound(snapshot, initialized_archive, bounded, occupied):
    from threading import Event

    from django.core.signals import request_finished

    from archivebox.core.asgi import ArchiveBoxASGIHandler
    from archivebox.core.replay_admission import MAX_DEFERRED_RESPONSE_BYTES

    snapshot.url = "https://archivebox.io/screenshots/"
    snapshot.save(update_fields=["url"])
    scope = replay_scope(snapshot)
    size = 8 if bounded else MAX_DEFERRED_RESPONSE_BYTES + 1
    data = b"real replay bytes" * (size // 17 + 2)
    (snapshot.output_dir / "payload.txt").write_bytes(data)
    scope["headers"].append((b"range", f"bytes=0-{size - 1}".encode()))

    async def run():
        app = ReplayAdmission(request_stats.observe(ArchiveBoxASGIHandler()), max_active=occupied + 2)
        # Reproduce a busy worker with a single remaining ordinary slot.
        siblings = [ApplicationCommunicator(app, scope) for _ in range(occupied)]
        for sibling in siblings:
            assert not sibling.future.done()
        await asyncio.sleep(0)
        assert app.active == occupied
        loop = asyncio.get_running_loop()
        cleanup = asyncio.Event()
        finish_cleanup = Event()

        def hold_cleanup(**_kwargs):
            loop.call_soon_threadsafe(cleanup.set)
            assert finish_cleanup.wait(5)

        request_finished.connect(hold_cleanup, sender=ArchiveBoxASGIHandler)
        client = ApplicationCommunicator(app, scope)
        try:
            await client.send_input({"type": "http.request", "body": b"", "more_body": False})
            headers = await client.receive_output()
            assert headers["status"] == 206
            assert {name.lower(): val for name, val in headers["headers"]}[b"content-length"] == str(size).encode()
            await asyncio.wait_for(cleanup.wait(), 5)
            assert app.active == occupied + 1
            messages = []
            while not client.output_queue.empty():
                messages.append(client.output_queue.get_nowait())
            if bounded:
                assert not messages, "Sending all declared range bytes lets the client follow up before cleanup."
            else:
                assert b"".join(message.get("body", b"") for message in messages) == data[:size]
        finally:
            finish_cleanup.set()
            request_finished.disconnect(hold_cleanup, sender=ArchiveBoxASGIHandler)
            await client.wait(timeout=5)
            for sibling in siblings:
                await sibling.send_input({"type": "http.disconnect"})
            await asyncio.gather(*(sibling.wait(timeout=5) for sibling in siblings))

        assert app.active == 0
        while not client.output_queue.empty():
            messages.append(client.output_queue.get_nowait())
        assert b"".join(message.get("body", b"") for message in messages) == data[:size]
        assert not messages[-1].get("body") and not messages[-1].get("more_body")
        assert (await exchange(app, scope))[0]["status"] == 206

    asyncio.run(run())


@pytest.mark.parametrize("initial_limit", (2, None))
@pytest.mark.parametrize(
    ("source", "blocks"),
    [(source, blocks) for source in ("replay", "importer_log", "crawl_file") for blocks in (0, 2)]
    + [("importer_icon", 0), ("importer_guide", 0)],
)
def test_full_file_sends_last_chunk_after_releasing_its_slot(
    snapshot,
    initialized_archive,
    admin_user,
    client,
    blocks,
    source,
    initial_limit,
):
    from threading import Event

    from django.core.signals import request_finished

    from archivebox.core.asgi import ArchiveBoxASGIHandler
    from archivebox.core.replay_admission import MAX_DEFERRED_RESPONSE_BYTES

    scope = replay_scope(snapshot)
    prefix_bytes = blocks * MAX_DEFERRED_RESPONSE_BYTES
    pattern = b"saved replay bytes"
    size = prefix_bytes + len(pattern)
    data = (pattern * (size // len(pattern) + 1))[:size]
    if source == "importer_log":
        from archivebox.importers.diagnostics import run_directory
        from archivebox.importers.models import ImporterRun, ImporterSource

        importer = ImporterSource.objects.create(
            created_by=admin_user,
            name="Diagnostic files",
            plugin="importer_rss",
            feed="feed",
            enabled=False,
        )
        importer_run = ImporterRun.objects.create(source=importer, status="failed")
        directory = run_directory(importer_run)
        directory.mkdir(parents=True)
        (directory / "harness.log").write_bytes(data)
        client.force_login(admin_user)
        session = client.cookies[settings.SESSION_COOKIE_NAME].value
        path = f"/admin/importers/runs/{importer_run.pk}/logs/harness.log/"
        scope.update(
            path=path,
            raw_path=path.encode(),
            query_string=b"",
            headers=[
                (b"host", urlsplit(get_admin_base_url()).netloc.encode()),
                (b"cookie", f"{settings.SESSION_COOKIE_NAME}={session}".encode()),
            ],
        )
    elif source in ("importer_icon", "importer_guide"):
        from archivebox.importers.catalog import get_importer
        from archivebox.plugins.discovery import get_plugin_catalog

        plugin, feed = "importer_rss", "feed"
        definition = get_importer(plugin, feed)
        if source == "importer_icon":
            name = definition.icon
            path = f"/admin/importers/icon/{plugin}/{feed}/"
        else:
            step, name = next((index, entry["image"]) for index, entry in enumerate(definition.setup) if entry.get("image"))
            path = f"/admin/importers/guide/{plugin}/{feed}/{step}/"
        data = (get_plugin_catalog()[plugin].path / name).read_bytes()
        prefix_bytes = (len(data) - 1) // MAX_DEFERRED_RESPONSE_BYTES * MAX_DEFERRED_RESPONSE_BYTES
        client.force_login(admin_user)
        session = client.cookies[settings.SESSION_COOKIE_NAME].value
        scope.update(
            path=path,
            raw_path=path.encode(),
            query_string=b"",
            headers=[
                (b"host", urlsplit(get_admin_base_url()).netloc.encode()),
                (b"cookie", f"{settings.SESSION_COOKIE_NAME}={session}".encode()),
            ],
        )
    elif source == "crawl_file":
        crawl = Crawl.objects.create(
            urls=snapshot.url,
            status=Crawl.StatusChoices.SEALED,
            retry_at=None,
            created_by=admin_user,
            config={"PERMISSIONS": "public"},
        )
        crawl_directory = crawl.output_dir
        crawl_directory.mkdir(parents=True, exist_ok=True)
        (crawl_directory / "payload.txt").write_bytes(data)
        path = f"/api/v1/crawls/crawl/{crawl.pk}/files/payload.txt"
        scope.update(
            path=path,
            raw_path=path.encode(),
            query_string=b"",
            headers=[(b"host", urlsplit(get_api_base_url()).netloc.encode())],
        )
    else:
        (snapshot.output_dir / "payload.txt").write_bytes(data)

    async def run():
        remaining_prefix = prefix_bytes

        def after_prefix(message):
            nonlocal remaining_prefix
            if message["type"] == "http.response.start" and prefix_bytes == 0:
                app.max_active = 2
            elif message["type"] == "http.response.body" and remaining_prefix:
                remaining_prefix -= len(message.get("body", b""))
                if remaining_prefix == 0:
                    app.max_active = 2

        handler = _after_response_message(request_stats.observe(ArchiveBoxASGIHandler()), after_prefix)
        app = ReplayAdmission(handler, max_active=2)
        app.max_active = initial_limit
        loop = asyncio.get_running_loop()
        cleanup = asyncio.Event()
        finish_cleanup = Event()

        def hold_cleanup(**_kwargs):
            loop.call_soon_threadsafe(cleanup.set)
            assert finish_cleanup.wait(5)

        request_finished.connect(hold_cleanup, sender=ArchiveBoxASGIHandler)
        client = ApplicationCommunicator(app, scope)
        try:
            await client.send_input({"type": "http.request", "body": b"", "more_body": False})
            headers = await client.receive_output()
            assert headers["status"] == 200
            assert {name.lower(): value for name, value in headers["headers"]}[b"content-length"] == str(len(data)).encode()
            await asyncio.wait_for(cleanup.wait(), 5)
            assert app.active == 1
            observed = []
            while not client.output_queue.empty():
                observed.append(client.output_queue.get_nowait())
            assert b"".join(message.get("body", b"") for message in observed) == data[:prefix_bytes]
            assert all(message.get("more_body") for message in observed)
            assert (await exchange(app, scope))[0]["status"] == 429
            request_finished.disconnect(hold_cleanup, sender=ArchiveBoxASGIHandler)
            finish_cleanup.set()
            last_chunk = await client.receive_output()
            assert last_chunk.get("body") == data[prefix_bytes:]
            assert app.active == 0

            # A client needs no empty ASGI frame to follow Content-Length's last byte.
            following = await exchange(app, scope)
            assert following[0]["status"] == 200
            assert b"".join(message.get("body", b"") for message in following[1:]) == data
            if source in ("importer_icon", "importer_guide"):
                unauthenticated = {**scope, "headers": [(name, value) for name, value in scope["headers"] if name != b"cookie"]}
                denied = (await exchange(app, unauthenticated))[0]
                assert denied["status"] == 302
                assert {name.lower(): value for name, value in denied["headers"]}[b"location"].startswith(b"/admin/login/")
            assert not (await client.receive_output()).get("more_body")
        finally:
            request_finished.disconnect(hold_cleanup, sender=ArchiveBoxASGIHandler)
            finish_cleanup.set()
            await client.wait(timeout=5)

    asyncio.run(run())


def test_private_fixed_replay_disconnects_during_deferred_delivery(snapshot, initialized_archive, admin_user, client):
    from archivebox.core.asgi import ArchiveBoxASGIHandler
    from archivebox.workers.request_activity import request_stats

    scope = replay_scope(snapshot)
    snapshot.config = {**snapshot.config, "PERMISSIONS": "private"}
    snapshot.save(update_fields=["config"])
    data = (snapshot.output_dir / "payload.txt").read_bytes()
    client.force_login(admin_user)
    session = client.cookies[settings.SESSION_COOKIE_NAME].value
    authenticated = {**scope, "headers": [*scope["headers"], (b"cookie", f"{settings.SESSION_COOKIE_NAME}={session}".encode())]}

    async def run():
        app = ReplayAdmission(request_stats.observe(ArchiveBoxASGIHandler()), max_active=2)
        incoming = asyncio.Queue()
        sending, release = asyncio.Event(), asyncio.Event()
        messages = []

        async def send(message):
            if message.get("body"):
                sending.set()
                await release.wait()
            messages.append(message)

        incoming.put_nowait({"type": "http.request", "body": b"", "more_body": False})
        task = asyncio.create_task(app(authenticated, incoming.get, send))
        try:
            await asyncio.wait_for(sending.wait(), 5)
            assert messages[0]["status"] == 200
            assert {name.lower(): value for name, value in messages[0]["headers"]}[b"content-length"] == str(len(data)).encode()
            assert app.active == sum(request_stats.counts().values()) == 0

            # The last bytes are already buffered. A stalled client must not
            # hold admission or make its authorized response reusable by others.
            denied = await exchange(app, scope)
            assert denied[0]["status"] == 302
            assert data not in b"".join(message.get("body", b"") for message in denied)
            following = await exchange(app, authenticated)
            assert following[0]["status"] == 200
            assert b"".join(message.get("body", b"") for message in following) == data
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        assert [message["type"] for message in messages] == ["http.response.start"]
        assert app.active == sum(request_stats.counts().values()) == 0

    asyncio.run(run())


def test_authenticated_save_and_persona_lookup_are_admitted_during_replay_pressure(snapshot, admin_user, recursive_test_site):
    token = APIToken.objects.create(created_by=admin_user)
    wrong_token = APIToken.objects.create(created_by=admin_user, expires=timezone.now() - timedelta(seconds=1))
    ordinary = replay_scope(snapshot)
    api = urlsplit(get_api_base_url())
    url = recursive_test_site["root_url"]
    headers = {"Authorization": f"Bearer {token.token}"}

    async def run():
        app = ReplayAdmission(ASGIHandler(), max_active=3)
        occupied = [ApplicationCommunicator(app, ordinary) for _ in range(2)]
        try:
            for client in occupied:
                assert not client.future.done()
            await asyncio.sleep(0)
            assert app.active == 2
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=api.geturl()) as client:
                # Real production-facing routes, real Django auth, and real crawl queue writes.
                forged = await client.post(
                    "/api/v1/cli/add",
                    headers={"Authorization": f"Bearer {wrong_token.token}"},
                    json={"urls": [url]},
                )
                assert forged.status_code == 429
                unauth = await client.post("/api/v1/cli/add", json={"urls": [url]})
                assert unauth.status_code == 429
                lookup = await client.get("/api/v1/personas/personas", params={"offset": 0}, headers=headers)
                assert lookup.status_code == 200, lookup.text
                assert "items" in lookup.json()
                other_api = await client.get("/api/v1/core/snapshots", headers=headers)
                assert other_api.status_code == 429
                response = await client.post("/api/v1/cli/add", headers=headers, json={"urls": [url]})
                assert response.status_code == 200, response.text
                receipt = response.json()
                assert receipt["success"]
                assert receipt["result"]["queued_urls"] == [url]
                assert app.active == 2
                return receipt["result"]["crawl_id"]
        finally:
            for client in occupied:
                await client.send_input({"type": "http.disconnect"})
            await asyncio.gather(*(client.wait(timeout=5) for client in occupied))

    crawl_id = asyncio.run(run())
    crawl = Crawl.objects.get(pk=crawl_id)
    assert crawl.created_by_id == admin_user.pk
    assert crawl.urls == url


def test_browser_save_reserve_preserves_csrf_and_stays_bounded(snapshot, admin_client, api_token, recursive_test_site):
    from archivebox.tests.test_ui_add_view import _csrf_test_add_data

    Persona.get_or_create_default()

    ordinary = replay_scope(snapshot)
    admin_base = get_admin_base_url()
    api_base = get_api_base_url()
    session_cookie = admin_client.cookies[settings.SESSION_COOKIE_NAME].value
    csrf = admin_client.get("/add/", HTTP_HOST=urlsplit(admin_base).netloc).cookies[settings.CSRF_COOKIE_NAME].value
    url = recursive_test_site["root_url"]

    async def run():
        app = ReplayAdmission(ASGIHandler(), max_active=1)
        occupied = ApplicationCommunicator(app, ordinary)
        assert not occupied.future.done()
        await asyncio.sleep(0)
        assert app.active == 1
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport,
                base_url=admin_base,
                cookies={settings.SESSION_COOKIE_NAME: session_cookie},
            ) as admin:
                missing_csrf = await admin.post("/add/", data=_csrf_test_add_data(url))
                assert missing_csrf.status_code == 403

                # Keep one genuinely authenticated request's body open. It can
                # use the reserve, but another save cannot exceed the bound.
                started, disconnect = asyncio.Event(), asyncio.Event()

                async def receive():
                    started.set()
                    await disconnect.wait()
                    return {"type": "http.disconnect"}

                scope = {
                    **ordinary,
                    "method": "POST",
                    "path": "/api/v1/cli/add",
                    "raw_path": b"/api/v1/cli/add",
                    "query_string": b"",
                    "scheme": urlsplit(api_base).scheme,
                    "headers": [(b"host", urlsplit(api_base).netloc.encode()), (b"x-archivebox-api-key", api_token.token.encode())],
                }
                reserved = asyncio.create_task(app(scope, receive, asyncio.Queue().put))
                try:
                    await asyncio.wait_for(started.wait(), 5)
                    assert app.active == 2
                    assert (await admin.post("/add/", data=_csrf_test_add_data(url))).status_code == 429
                finally:
                    disconnect.set()
                    await asyncio.wait_for(reserved, 5)
                assert app.active == 1

                # The reserve is reusable, even with the original replay still
                # holding its slot. Supply a real Django CSRF cookie and token.
                admin.cookies.set(settings.CSRF_COOKIE_NAME, csrf)
                saved = await admin.post("/add/", data={**_csrf_test_add_data(url), "csrfmiddlewaretoken": csrf})
                assert saved.status_code == 302, [line.strip() for line in saved.text.splitlines() if "errorlist" in line][:10]
                assert app.active == 1
        finally:
            await occupied.send_input({"type": "http.disconnect"})
            await occupied.wait(timeout=5)

    asyncio.run(run())
    assert Crawl.objects.filter(urls=url).exists()


@pytest.mark.parametrize("disconnect", [False, True])
def test_overload_distinguishes_replay_disconnect_cleanup_from_streaming(snapshot, initialized_archive, caplog, disconnect):
    from threading import Event

    import psutil
    from django.core.signals import request_finished

    from archivebox.core.asgi import ArchiveBoxASGIHandler
    from archivebox.workers.request_activity import request_stats

    scope = replay_scope(snapshot)
    payload = b"real replay bytes" * 8192
    payload_file = (snapshot.output_dir / "payload.txt").resolve()
    payload_file.write_bytes(payload)
    wants_json = {**scope, "headers": [*scope["headers"], (b"accept", b"application/json")]}

    async def run():
        app = ReplayAdmission(request_stats.observe(ArchiveBoxASGIHandler()), max_active=2)
        loop = asyncio.get_running_loop()
        sending, cleanup_entered, release_send = asyncio.Event(), asyncio.Event(), asyncio.Event()
        release_cleanup = Event()
        outputs = []
        process = psutil.Process()

        def hold_response_cleanup(**_kwargs):
            loop.call_soon_threadsafe(cleanup_entered.set)
            assert release_cleanup.wait(5)

        async def send(message):
            if message["type"] == "http.response.body":
                sending.set()
                await release_send.wait()
            outputs.append(message)

        incoming = asyncio.Queue()
        incoming.put_nowait({"type": "http.request", "body": b"", "more_body": False})
        request_finished.connect(hold_response_cleanup, sender=ArchiveBoxASGIHandler)
        task = asyncio.create_task(app(scope, incoming.get, send))
        try:
            await asyncio.wait_for(sending.wait(), 5)
            assert outputs[0]["status"] == 200
            assert str(payload_file) in {entry.path for entry in process.open_files()}
            if disconnect:
                incoming.put_nowait({"type": "http.disconnect"})
                await asyncio.wait_for(cleanup_entered.wait(), 5)
                assert str(payload_file) not in {entry.path for entry in process.open_files()}
            assert app.active == 1
            assert request_stats.counts()["snapshot_replay.body_started"] == 1

            rejected = await exchange(app, wants_json)
            assert rejected[0]["status"] == 429
            data = json.loads(rejected[-1]["body"])
            assert data["request_stages"] == {"body_started": 1}
            assert "replay_disconnect_cleanup" not in data
            records = [record for record in caplog.records if record.getMessage().startswith("HTTP request rejected:")]
            assert len(records) == 1
            assert "never-log" not in records[0].getMessage() and "payload.txt" not in records[0].getMessage()
            assert "replay_disconnect_cleanup=" in records[0].getMessage()
            observation = records[0].args[-2]
            assert observation["count"] == int(disconnect)
            if disconnect:
                assert 0 <= observation["oldest_sample_ms"] <= 5000
            else:
                assert observation["oldest_sample_ms"] is None
        finally:
            release_send.set()
            release_cleanup.set()
            try:
                await asyncio.wait_for(task, 5)
            finally:
                request_finished.disconnect(hold_response_cleanup, sender=ArchiveBoxASGIHandler)

        assert app.active == 0
        assert sum(request_stats.counts().values()) == 0
        assert b"".join(message.get("body", b"") for message in outputs) == (b"" if disconnect else payload)
        completed = await exchange(app, scope)
        assert completed[0]["status"] == 200
        assert b"".join(message.get("body", b"") for message in completed) == payload

    logger = logging.getLogger("uvicorn.error")
    propagates = logger.propagate
    logger.propagate = False
    try:
        with caplog.at_level(logging.INFO, logger="uvicorn.error"):
            logger.addHandler(caplog.handler)
            try:
                asyncio.run(run())
            finally:
                logger.removeHandler(caplog.handler)
    finally:
        logger.propagate = propagates


@pytest.mark.parametrize("shape", ("raw_output", "detail", "domain_lookup"))
def test_overload_logs_pending_replay_shape_and_age_before_headers(snapshot, initialized_archive, caplog, shape):
    from threading import Event, getprofile, setprofile

    from archivebox.core.asgi import ArchiveBoxASGIHandler
    from archivebox.core.routes_util import get_web_base_url
    from archivebox.core.views import SnapshotPathView, _resolve_archiveresult_relpath

    caplog.set_level(logging.INFO, logger="uvicorn.error")
    scope = replay_scope(snapshot)
    blocked = _resolve_archiveresult_relpath
    if shape in {"detail", "domain_lookup"}:
        path = "/" + snapshot.url_path
        if shape == "domain_lookup":
            path = path.rsplit("/", 1)[0]
        scope = {
            **scope,
            "path": path,
            "raw_path": path.encode(),
            "headers": [(b"host", urlsplit(get_web_base_url()).netloc.encode())],
        }
        blocked = SnapshotPathView.get
    releases_view = Event()

    async def run():
        loop = asyncio.get_running_loop()
        entered_view = asyncio.Event()

        def hold_replay(frame, event, _arg):
            if event == "call" and frame.f_code is blocked.__code__:
                loop.call_soon_threadsafe(entered_view.set)
                assert releases_view.wait(5)

        profile = getprofile()
        setprofile(hold_replay)
        occupied = None
        try:
            app = ReplayAdmission(request_stats.observe(ArchiveBoxASGIHandler()), max_active=2)
            occupied = ApplicationCommunicator(app, scope)
            assert not occupied.future.done()
            await occupied.send_input({"type": "http.request", "body": b"", "more_body": False})
            await asyncio.wait_for(entered_view.wait(), 5)
            assert occupied.output_queue.empty()
            rejected = await exchange(app, {**scope, "headers": [*scope["headers"], (b"accept", b"application/json")]})
            assert rejected[0]["status"] == 429
            assert "pending_replays" not in json.loads(rejected[-1]["body"])
            records = [record for record in caplog.records if record.getMessage().startswith("HTTP request rejected:")]
            assert len(records) == 1
            assert "never-log" not in records[0].getMessage()
            assert "payload.txt" not in records[0].getMessage()
            assert str(snapshot.pk) not in records[0].getMessage()
            assert "pending_replays=" in records[0].getMessage()
            rows = records[0].args[-1]
            assert len(rows) == 1
            assert rows[0]["shape"] == shape
            assert 0 < rows[0]["elapsed_ms"] <= 5000
            assert occupied.output_queue.empty()
        finally:
            releases_view.set()
            setprofile(profile)
            if occupied is not None:
                await occupied.wait(timeout=5)
        assert (await occupied.receive_output())["status"] == (302 if shape == "domain_lookup" else 200)
        if shape == "raw_output":
            assert (await occupied.receive_output())["body"] == b"real replay bytes"

    logger = logging.getLogger("uvicorn.error")
    propagates = logger.propagate
    logger.propagate = False
    logger.addHandler(caplog.handler)
    try:
        asyncio.run(run())
    finally:
        logger.removeHandler(caplog.handler)
        logger.propagate = propagates


def test_replay_callsite_distinguishes_live_legacy_snapshot_root_probes(snapshot, tmp_path):
    from pathlib import Path
    from threading import get_ident

    from archivebox.core.replay_timing import replay_io_callsite
    from archivebox.misc.replay_open import select_output_root

    snapshot.fs_version = "0.9.0"
    *_, legacy = snapshot.storage_path_candidates()
    legacy.parent.mkdir(parents=True, exist_ok=True)
    target = tmp_path / "legacy-replay-target"
    target.mkdir()
    legacy.symlink_to(target, target_is_directory=True)

    methods = {getattr(Path, name).__code__: name for name in ("exists", "is_symlink", "resolve")}
    observed = []

    def observe(frame, event, _arg):
        if event == "call" and frame.f_code in methods and frame.f_back.f_code is select_output_root.__code__:
            observed.append((methods[frame.f_code], frame.f_back.f_lineno, replay_io_callsite(get_ident())))

    profile = sys.getprofile()
    sys.setprofile(observe)
    try:
        assert snapshot.output_dir == target.resolve()
        symlink_probes, observed = observed, []
        legacy.unlink()
        legacy.mkdir()
        assert snapshot.output_dir == legacy
    finally:
        sys.setprofile(profile)

    assert {name for name, _, _ in symlink_probes} == {"exists", "is_symlink", "resolve"}
    assert {name for name, _, _ in observed} == {"exists", "is_symlink"}
    assert {line for name, line, _ in observed if name == "exists"} > {line for name, line, _ in symlink_probes if name == "exists"}
    for name, line, callsite in symlink_probes + observed:
        assert callsite == f"output_dir:{line}:{name}"
    assert replay_io_callsite(get_ident()) == "not-in-storage-handler"


def test_stalled_replay_deadline_keeps_slots_and_preserves_started_ranges_and_saving(
    snapshot,
    initialized_archive,
    admin_user,
    recursive_test_site,
    caplog,
):
    from threading import Event, getprofile, setprofile

    from archivebox.core.asgi import ArchiveBoxASGIHandler
    from archivebox.misc.serve_static import _resolve_contained_path

    token = APIToken.objects.create(created_by=admin_user)
    api = get_api_base_url()
    url = recursive_test_site["root_url"]
    scope = replay_scope(snapshot)
    range_scope = {**scope, "headers": [*scope["headers"], (b"range", b"bytes=0-3")]}
    release = Event()

    async def run():
        app = ReplayAdmission(request_stats.observe(ArchiveBoxASGIHandler()), max_active=5)
        loop = asyncio.get_running_loop()
        entered = asyncio.Queue()
        range_input, range_output = asyncio.Queue(), asyncio.Queue()
        range_body, release_range = asyncio.Event(), asyncio.Event()
        disconnected_input, disconnected_timeout = asyncio.Queue(), asyncio.Event()
        initial = {"type": "http.request", "body": b"", "more_body": False}

        def hold_replay(frame, event, _arg):
            if event == "call" and frame.f_code is _resolve_contained_path.__code__:
                loop.call_soon_threadsafe(entered.put_nowait, None)
                assert release.wait(30)

        async def send_range(message):
            if message["type"] == "http.response.body" and message.get("body"):
                range_body.set()
                await release_range.wait()
            await range_output.put(message)

        async def send_disconnected(message):
            assert message["type"] == "http.response.start" and message["status"] == 504
            disconnected_timeout.set()
            raise BrokenPipeError()

        range_task = asyncio.create_task(app(range_scope, range_input.get, send_range))
        await range_input.put(initial)
        previous = getprofile()
        stalled = []
        disconnected_task = None
        try:
            start = await asyncio.wait_for(range_output.get(), 5)
            assert start["status"] == 206
            assert {name.lower(): value for name, value in start["headers"]}[b"content-range"] == b"bytes 0-3/17"
            await asyncio.wait_for(range_body.wait(), 5)

            setprofile(hold_replay)
            stalled = [ApplicationCommunicator(app, {**scope, "method": method}) for method in ("GET", "HEAD")]
            for client in stalled:
                await client.send_input(initial)
            disconnected_task = asyncio.create_task(app(scope, disconnected_input.get, send_disconnected))
            await disconnected_input.put(initial)
            for _ in range(3):
                await asyncio.wait_for(entered.get(), 5)
            async with asyncio.timeout(5):
                while not any(record.getMessage().startswith("Replay storage wait pending:") for record in caplog.records):
                    await asyncio.sleep(0.01)
            assert all(client.output_queue.empty() for client in stalled)
            responses = await asyncio.wait_for(asyncio.gather(*(client.output_queue.get() for client in stalled)), 18)
            for start in responses:
                assert start["status"] == 504
                assert (b"cache-control", b"no-store") in start["headers"]
            for client, has_body in zip(stalled, (True, False)):
                body = await client.receive_output(timeout=1)
                assert body["type"] == "http.response.body" and bool(body["body"]) == has_body
            await stalled[1].send_input({"type": "http.disconnect"})
            await asyncio.wait_for(disconnected_timeout.wait(), 1)

            # The clients were answered but the original views still own
            # their threads. The already started range also keeps its slot.
            assert app.active == 4
            assert all(not client.future.done() for client in stalled)
            assert not disconnected_task.done() and not range_task.done()
            assert range_output.empty()
            sampled = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Replay preheader timeout")]
            assert len(sampled) == 3
            assert all("during validate_output_target after" in message and "at _resolve_contained_path:" in message for message in sampled)
            assert (await exchange(app, scope))[0]["status"] == 429
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=api) as client:
                saved = await client.post("/api/v1/cli/add", headers={"Authorization": f"Bearer {token.token}"}, json={"urls": [url]})
                assert saved.status_code == 200, saved.text
                receipt = saved.json()
                assert receipt["success"] and receipt["result"]["queued_urls"] == [url]
                assert app.active == 4
        finally:
            release.set()
            release_range.set()
            setprofile(previous)
            tasks = [range_task, *([disconnected_task] if disconnected_task is not None else [])]
            await asyncio.wait_for(asyncio.gather(*tasks, *(client.wait(timeout=5) for client in stalled)), 5)
        assert app.active == 0
        assert all(client.output_queue.empty() for client in stalled)
        waiting = {record.args[0]: record for record in caplog.records if record.getMessage().startswith("Replay storage wait pending:")}
        returned = {record.args[0]: record for record in caplog.records if record.getMessage().startswith("Replay storage wait returned:")}
        assert 1 <= len(waiting) <= 2
        timed_out = {}
        for record in caplog.records:
            message = record.getMessage()
            if message.startswith("Replay preheader timeout during"):
                timing = re.search(
                    r" wait=(\d+:\d+) admission_to_replay_ms=([0-9.]+) callback_late_ms=[0-9.]+"
                    r" pid=\d+ admit_to_schedule_ms=([0-9.]+) admit_to_arm_ms=([0-9.]+)$",
                    message,
                )
                assert timing
                assert float(timing[2]) <= float(timing[3]) <= float(timing[4])
                timed_out[timing[1]] = record
        assert len(timed_out) == 3
        assert returned.keys() == timed_out.keys() | waiting.keys()
        assert all(returned[key].args[-1] >= record.args[1] for key, record in timed_out.items())
        assert all(record.args[2] > 0 and "at _resolve_contained_path:" in record.getMessage() for record in waiting.values())
        assert all(returned[key].args[-1] >= record.args[-2] >= 1000 for key, record in waiting.items())
        assert all(
            "never-log" not in record.getMessage() and "payload.txt" not in record.getMessage()
            for record in [*waiting.values(), *returned.values()]
        )
        body = []
        while not range_output.empty():
            message = range_output.get_nowait()
            assert message["type"] == "http.response.body"
            body.append(message.get("body", b""))
        assert b"".join(body) == b"real"
        assert (await exchange(app, scope))[0]["status"] == 200

    logger = logging.getLogger("uvicorn.error")
    propagates = logger.propagate
    logger.propagate = False
    logger.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.INFO, logger=logger.name):
            asyncio.run(run())
    finally:
        logger.removeHandler(caplog.handler)
        logger.propagate = propagates
    assert Crawl.objects.filter(urls=url, created_by=admin_user).exists()


def test_replay_slow_sample_groups_real_lexical_paths_without_logging_them(snapshot):
    from pathlib import Path
    from threading import get_ident

    from django.test import override_settings

    from archivebox.core.replay_timing import replay_io_sample
    from archivebox.misc.replay_open import select_output_root
    from archivebox.misc.serve_static import _open_archive_path

    snapshot.fs_version = "0.9.0"
    current = snapshot.storage_path_candidates()[0]
    peers = [current / "private-capture-name" / filename for filename in ("first.log", "second.log")]
    peers.append(current / "different-capture-name" / "third.log")
    for path in peers:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("genuine local replay file")
    candidate = Path.exists.__code__
    samples = []

    def collect(frame, event, _arg):
        if event == "call" and frame.f_code is candidate and frame.f_back.f_code is select_output_root.__code__:
            samples.append(replay_io_sample(get_ident(), include_parent_groups=True))
        elif event == "return" and frame.f_code is unwrap(_open_archive_path).__code__ and _arg is not None:
            samples.append(replay_io_sample(get_ident(), include_parent_groups=True))

    def run():
        previous = sys.getprofile()
        sys.setprofile(collect)
        try:
            assert snapshot.output_dir == current
            for path in peers:
                with _open_archive_path(current, path.relative_to(current).as_posix()) as opened:
                    assert opened[4].st_size == len("genuine local replay file")
        finally:
            sys.setprofile(previous)

    with override_settings(REPLAY_PHASE_TIMING=False):
        run()
    assert len(samples) == 4 and all(not parents for _, parents in samples)
    samples.clear()

    with override_settings(REPLAY_PHASE_TIMING=True):
        run()
    assert len(samples) == 4, samples
    (root_site, root), (first_site, first), (_, second), (_, third) = samples
    assert root_site.startswith("output_dir:") and root_site.endswith(":exists")
    assert first_site.startswith("_open_archive_path:")
    assert root and first and second and third
    assert first == second and first[:-1] == third[:-1] and first[-1] != third[-1]
    assert first[: len(root)] == root
    assert all(
        len(digest) == 16 and all(ch in "0123456789abcdef" for ch in digest)
        for digest in (group.split(":", 1)[-1] for group in [*root, *first, *third])
    )
    assert not any(value in str(samples) for value in (str(current), str(snapshot.pk), "private-capture-name", "first.log"))


def test_replay_slow_sample_distinguishes_directory_and_link_containment(tmp_path, settings):
    from threading import get_ident

    from django.test import RequestFactory

    from archivebox.core.replay_timing import replay_io_sample
    from archivebox.misc.serve_static import _render_directory_index, _resolve_contained_path, _resolve_existing_path

    settings.REPLAY_PHASE_TIMING = True
    root = tmp_path.resolve()
    directory = root / "replay-directory"
    directory.mkdir()
    target = directory / "captured-output.txt"
    target.write_text("captured bytes")
    (directory / "contained-alias.txt").symlink_to(target.name)
    observed = []

    def collect(frame, event, _arg):
        if event == "call" and frame.f_code is _resolve_existing_path.__code__:
            index = frame.f_back.f_back
            observed.append(
                (
                    frame.f_lineno,
                    index.f_lineno if index.f_code is _render_directory_index.__code__ else None,
                    replay_io_sample(get_ident(), include_parent_groups=True),
                ),
            )

    previous = sys.getprofile()
    sys.setprofile(collect)
    try:
        assert _resolve_contained_path(root, target) == target
        page = _render_directory_index(RequestFactory().get("/nested/?files=1"), "nested", directory, root)
    finally:
        sys.setprofile(previous)

    assert page.status_code == 200 and b"contained-alias.txt" in page.content
    (ordinary_line, ordinary_caller, ordinary), (directory_line, directory_caller, directory_sample), (link_line, link_caller, link) = (
        observed
    )
    assert ordinary_caller is None
    assert directory_caller is not None and link_caller is not None and directory_caller != link_caller
    assert ordinary == (f"_resolve_existing_path:{ordinary_line}", ())
    assert directory_sample == (f"_resolve_existing_path:{directory_line} caller=_render_directory_index:{directory_caller}", ())
    assert link == (f"_resolve_existing_path:{link_line} caller=_render_directory_index:{link_caller}", ())
    assert all(str(root) not in name and "contained-alias" not in name for _, _, (name, _) in observed)


def test_pending_source_open_log_names_blocked_read_syscall(snapshot, initialized_archive, caplog):
    import os
    import re
    import threading
    from pathlib import Path

    from archivebox.core.asgi import ArchiveBoxASGIHandler

    caplog.set_level(logging.INFO, logger="uvicorn.error")
    scope = replay_scope(snapshot)
    reader, writer = os.pipe()
    thread_ids = []

    async def run():
        app = ReplayAdmission(request_stats.observe(ArchiveBoxASGIHandler()), max_active=5)
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()

        def hold_path_open(frame, event, _arg):
            caller = frame.f_back
            if event == "call" and frame.f_code is Path.open.__code__ and caller is not None and caller.f_code.co_name == "open_source":
                thread_ids.append(threading.get_native_id())
                loop.call_soon_threadsafe(entered.set)
                assert os.read(reader, 1) == b"x"

        previous = threading.getprofile()
        threading.setprofile(hold_path_open)
        task = asyncio.create_task(exchange(app, scope))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            async with asyncio.timeout(5):
                while not any(record.getMessage().startswith("Replay storage wait pending:") for record in caplog.records):
                    await asyncio.sleep(0.01)
        finally:
            os.write(writer, b"x")
            threading.setprofile(previous)
            response = await asyncio.wait_for(task, 5)
        assert response[0]["status"] == 200
        assert b"".join(message.get("body", b"") for message in response) == b"real replay bytes"

    logger = logging.getLogger("uvicorn.error")
    propagates = logger.propagate
    logger.propagate = False
    logger.addHandler(caplog.handler)
    try:
        asyncio.run(run())
    finally:
        logger.removeHandler(caplog.handler)
        logger.propagate = propagates
        os.close(reader)
        os.close(writer)

    pending = [record.getMessage() for record in caplog.records if record.getMessage().startswith("Replay storage wait pending:")]
    assert len(pending) == 1 and len(thread_ids) == 1
    phase = rf"Replay storage wait pending: wait={thread_ids[0]}:\d+ pid={os.getpid()} tid={thread_ids[0]} phase=source_open elapsed_ms=\d+\.\d+ at open_source:\d+"
    if sys.platform == "linux":
        match = re.fullmatch(rf"{phase} syscall=(\d+) arch={re.escape(os.uname().machine)}", pending[0])
        assert match, pending
        if expected := {"aarch64": "63", "x86_64": "0"}.get(os.uname().machine):
            assert match.group(1) == expected
    else:
        assert re.fullmatch(phase, pending[0]), pending


def test_exited_native_thread_has_no_replay_syscall():
    from threading import Thread, get_native_id

    from archivebox.core.replay_timing import replay_io_syscall

    native_ids = []
    thread = Thread(target=lambda: native_ids.append(get_native_id()))
    thread.start()
    thread.join()
    assert len(native_ids) == 1
    assert replay_io_syscall(native_ids[0]) is None


def test_replay_kernel_wait_omits_running_or_exited_thread():
    from threading import Thread, get_native_id

    from archivebox.core.replay_timing import replay_io_kernel_wait

    native_ids = []
    thread = Thread(target=lambda: native_ids.append(get_native_id()))
    thread.start()
    thread.join()
    assert len(native_ids) == 1
    assert replay_io_kernel_wait(native_ids[0]) is None
    assert replay_io_kernel_wait(get_native_id()) is None


@pytest.mark.parametrize(
    ("wchan", "expected"),
    [
        (b"folio_wait_bit_common\n", "folio_wait"),
        (b"request_wait_answer\n", "fuse"),
        (b"d_alloc_parallel\n", "dentry_parallel"),
        (b"folio_wait_bit_common_trampoline\n", None),
        (b"0\n", None),
    ],
)
def test_replay_kernel_wait_only_reports_allowlisted_labels(monkeypatch, wchan, expected):
    from io import BytesIO
    from types import SimpleNamespace

    from archivebox.core import replay_timing

    def read_wchan(path, mode, *, buffering):
        assert (path, mode, buffering) == ("/proc/self/task/123/wchan", "rb", 0)
        return BytesIO(wchan)

    monkeypatch.setattr(replay_timing, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(replay_timing, "open", read_wchan, raising=False)
    assert replay_timing.replay_io_kernel_wait(123) == expected


def test_installed_static_asset_does_not_take_an_ordinary_slot_or_skip_snapshot_auth(snapshot, initialized_archive, hermetic_lib_dir):
    import os
    from pathlib import Path

    from abx_plugins import get_plugins_dir
    from abx_plugins.plugins.base.testing import install_required_binary_from_config
    from archivebox.core.asgi import ArchiveBoxASGIHandler
    from archivebox.plugins.discovery import get_plugin_catalog, prepare_installed_static_assets

    scope = replay_scope(snapshot)
    library = hermetic_lib_dir
    # Exercise the installed worker through the same provider discovery and
    # asset preparation as the runner, including its actual gzip validator.
    env = {
        **os.environ,
        "ABXPKG_LIB_DIR": str(library),
        "CHROMEWEBSTORE_EXTENSIONS_DIR": str(library / "chromewebstore/extensions"),
    }
    install_required_binary_from_config(Path(get_plugins_dir()) / "archivewebpage", "archivewebpage", env=env)
    prepare_installed_static_assets({"archivewebpage": get_plugin_catalog()["archivewebpage"]}, env)
    path = "/_static/sw-index.js"
    cache = library / "cache/archivewebpage/_static"
    asset = json.loads((cache / "assets.json").read_text())["assets"][path.lstrip("/")]
    wire = (cache / asset["filename"]).read_bytes()
    assert gzip.decompress(wire)
    etag = asset["headers"]["ETag"].encode()
    request = {
        **scope,
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"serveIndex=1",
        "headers": [*scope["headers"], (b"accept-encoding", b"gzip")],
    }

    async def check_visibility(expected):
        app = ReplayAdmission(ArchiveBoxASGIHandler(), max_active=2)
        busy = ApplicationCommunicator(app, scope)
        assert not busy.future.done()
        await asyncio.sleep(0)
        try:
            assert app.active == 1
            result = await exchange(app, request)
            assert result[0]["status"] == expected
            assert app.active == 1 and app.active_static == app.waiting_static == 0
            if expected == 302:
                assert b"service-worker-allowed" not in {name.lower() for name, _ in result[0]["headers"]}
                return

            assert b"".join(message.get("body", b"") for message in result) == wire
            conditional = {**request, "headers": [*request["headers"], (b"if-none-match", etag)]}
            checked = await exchange(app, conditional)
            assert checked[0]["status"] == 304
            headers = {name.lower(): value for name, value in checked[0]["headers"]}
            assert headers[b"service-worker-allowed"] == b"/" and b"accept-encoding" in headers[b"vary"].lower()
            head = await exchange(app, {**request, "method": "HEAD"})
            assert head[0]["status"] == 200 and not b"".join(message.get("body", b"") for message in head)
            for unchanged in (
                scope,
                {**request, "query_string": b"serveIndex=0"},
                {**request, "headers": [*scope["headers"], (b"accept-encoding", b"gzip;q=0")]},
                {**request, "headers": [*request["headers"], (b"range", b"bytes=0-5")]},
            ):
                assert (await exchange(app, unchanged))[0]["status"] == 429
            assert not app.application.responses
        finally:
            await busy.send_input({"type": "http.disconnect"})
            await busy.wait(timeout=5)

    asyncio.run(check_visibility(200))
    snapshot.config = {**snapshot.config, "PERMISSIONS": "private"}
    snapshot.save(update_fields=["config"])
    asyncio.run(check_visibility(302))


def test_replay_slow_sample_distinguishes_cold_restore_stages(snapshot, settings, tmp_path, client):
    from tempfile import NamedTemporaryFile
    from threading import Semaphore, get_ident

    from django.core.files.base import File

    from archivebox.config.constants import CONSTANTS
    from archivebox.core.replay_timing import replay_io_sample
    from archivebox.core.routes_util import get_snapshot_host
    from archivebox.misc.db import wait_for_storage_upload
    from archivebox.storage.backends import read_remote
    from archivebox.storage.models import File as StoredFile
    from archivebox.storage.workers import upload_claim

    bucket = tmp_path / "private-test-bucket"
    settings.ARCHIVE_STORAGE_CACHE_MAX_BYTES = 1024 * 1024
    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": bucket}},
    }
    snapshot.config = {"PERMISSIONS": "public"}
    snapshot.save(update_fields=["config"])
    assert snapshot.seal()
    original = b"genuine cold replay fixture"
    output = snapshot.output_dir / "private-test-output.txt"
    name = output.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    StoredFile.objects.bulk_create([StoredFile(snapshot=snapshot, path=name, size=len(original))])
    remote = bucket / name
    remote.parent.mkdir(parents=True)
    remote.write_bytes(original)
    captured = {}
    stages = {
        Semaphore.acquire.__code__: "download_permit",
        read_remote.__code__: "remote_open",
        File.chunks.__code__: "remote_body",
        NamedTemporaryFile.__code__: "local_file",
        wait_for_storage_upload.__code__: "upload_wait",
    }

    def collect(frame, event, _arg):
        if event == "call" and frame.f_code in stages:
            callsite, _ = replay_io_sample(get_ident())
            if callsite.startswith("open_source:"):
                captured[stages[frame.f_code]] = callsite

    def request():
        previous = sys.getprofile()
        sys.setprofile(collect)
        try:
            return client.get("/private-test-output.txt?raw=1", headers={"Host": get_snapshot_host(str(snapshot.pk))})
        finally:
            sys.setprofile(previous)

    cold = request()
    assert cold.status_code == 200
    assert b"".join(cold.streaming_content) == original
    cold.close()
    assert output.read_bytes() == original
    assert set(captured) == {"download_permit", "remote_open", "remote_body", "local_file"}
    assert all(callsite.endswith(f" restore_stage={stage}") for stage, callsite in captured.items())
    assert not any(secret in str(captured) for secret in (str(bucket), output.name, str(snapshot.pk)))

    captured.clear()
    warm = request()
    assert warm.status_code == 200
    assert b"".join(warm.streaming_content) == original
    warm.close()
    assert not captured

    output.unlink()
    remote.unlink()
    with upload_claim(snapshot):
        assert request().status_code == 503
    assert captured["upload_wait"].endswith(" restore_stage=upload_wait")
