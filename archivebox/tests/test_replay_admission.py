import asyncio

import pytest
from asgiref.testing import ApplicationCommunicator
from django.core.handlers.asgi import ASGIHandler
from django.templatetags.static import static

from archivebox.core.replay_admission import ReplayAdmission
from archivebox.tests.test_replay_phase_timing import exchange, replay_scope

pytestmark = pytest.mark.django_db(transaction=True)


def test_replay_uses_every_available_request_slot(snapshot):
    scope = replay_scope(snapshot)

    async def run():
        app = ReplayAdmission(ASGIHandler(), max_active=5)
        occupied = [ApplicationCommunicator(app, scope) for _ in range(4)]
        try:
            for client in occupied:
                assert not client.future.done()
                await asyncio.sleep(0)
            assert app.active == 4
            # Hold real requests awaiting their bodies, then repeatedly use the
            # remaining slot. A capacity budget must not randomly reject work
            # while that slot is free, regardless of the replay URL's host.
            for _ in range(32):
                response = await exchange(app, scope)
                assert response[0]["status"] == 200
                assert app.active == 4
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
            # Archive bytes and query/representation variants still follow
            # their existing handlers; a warm public asset cannot serve them.
            for changed in (
                scope,
                {**asset, "query_string": b"preview=1"},
                {**asset, "headers": [*asset["headers"], (b"accept-encoding", b"gzip")]},
                {**asset, "headers": [*asset["headers"], (b"user-agent", b"GPTBot/1.0")]},
            ):
                assert (await exchange(app, changed))[0]["status"] == 429
        finally:
            await occupied.send_input({"type": "http.disconnect"})
            await occupied.wait(timeout=5)
        bot = {**asset, "headers": [*asset["headers"], (b"user-agent", b"GPTBot/1.0")]}
        assert (await exchange(app, bot))[0]["status"] == 403
        headers = {name.lower(): value for name, value in original[0]["headers"]}
        conditional = {**asset, "headers": [*asset["headers"], (b"if-none-match", headers[b"etag"])]}
        assert (await exchange(app, conditional))[0]["status"] == 304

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
            assert overloaded[-1]["body"] == b"Server is under high load. Please try again shortly.\n"
        health_scope = {**scope, "path": "/health/", "raw_path": b"/health/", "query_string": b""}
        health = await exchange(app, health_scope)
        assert health[0]["status"] == 429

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
        assert (await exchange(app, health_scope))[0]["status"] == 200

    asyncio.run(run())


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
