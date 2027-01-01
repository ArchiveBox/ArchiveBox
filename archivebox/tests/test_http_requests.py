"""Exercise HTTP admission through Django and ASGI transport waits."""

import asyncio
import time
import threading

import pytest
from asgiref.testing import ApplicationCommunicator
from django.core.handlers.asgi import ASGIHandler

from archivebox.core.http_admission import HTTPAdmission
from archivebox.tests.test_snapshot_timing import exchange, snapshot_scope

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("ending", ["disconnect", "cancel", "complete", "error"])
def test_real_request_lifetime(snapshot, ending, caplog):
    app = HTTPAdmission(ASGIHandler(), max_active=4)
    scope = snapshot_scope(snapshot)
    if ending == "error":
        scope["headers"].append((b"invalid-private-marker", None))

    async def run():
        client = ApplicationCommunicator(app, scope)
        assert not client.future.done()
        # The real handler waits for the first HTTP body message.
        await asyncio.sleep(0)
        assert app.active == 1
        assert not app.pending
        if ending == "cancel":
            client.future.cancel()
        elif ending == "disconnect":
            await client.send_input({"type": "http.disconnect"})
        else:
            await client.send_input({"type": "http.request", "body": b"", "more_body": False})
        if ending == "error":
            with pytest.raises(AttributeError):
                await client.wait(timeout=5)
        else:
            await client.wait(timeout=5)
        assert app.active == 0

    asyncio.run(run())
    assert "pending_asgi" not in caplog.text  # No new per-request logging.
    assert not app.pending


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_real_response_bytes_and_headers_unchanged(snapshot, method):
    app = HTTPAdmission(ASGIHandler(), max_active=4)
    scope = snapshot_scope(snapshot)
    scope["method"] = method
    plain = asyncio.run(exchange(ASGIHandler(), scope))
    observed = asyncio.run(exchange(app, scope))
    # Existing snapshot Server-Timing measures separate executions.
    for messages in (plain, observed):
        messages[0]["headers"] = [(k, v) for k, v in messages[0]["headers"] if k.lower() != b"server-timing"]
    assert plain == observed
    assert app.active == 0


@pytest.mark.parametrize("cancel", [False, True])
def test_real_stream_send_backpressure_and_cleanup(snapshot, cancel):
    app = HTTPAdmission(ASGIHandler(), max_active=4)
    scope = snapshot_scope(snapshot)

    async def run():
        incoming = asyncio.Queue()
        entered, release = asyncio.Event(), asyncio.Event()
        messages = []

        async def send(message):
            if message["type"] == "http.response.body":
                entered.set()
                await release.wait()
            messages.append(message)

        task = asyncio.create_task(app(scope, incoming.get, send))
        await incoming.put({"type": "http.request", "body": b"", "more_body": False})
        try:
            await asyncio.wait_for(entered.wait(), 5)
            assert app.active == 1 and not app.pending
        finally:
            if cancel:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 5)
            else:
                release.set()
                await asyncio.wait_for(task, 5)
        assert app.active == 0
        if not cancel:
            assert b"".join(m.get("body", b"") for m in messages) == b"real output bytes"

    closed = []

    def profile(frame, event, arg):
        if event == "call" and frame.f_code.co_name == "close" and frame.f_globals.get("__name__") == "django.http.response":
            closed.append(app.active)

    previous = threading.getprofile()
    threading.setprofile(profile)
    try:
        asyncio.run(run())
    finally:
        threading.setprofile(previous)
    if not cancel:
        assert closed and all(count == 1 for count in closed)


def test_real_health_exchange_overhead(caplog):
    app = HTTPAdmission(ASGIHandler(), max_active=4)
    scope = {"type": "http", "method": "GET", "path": "/health/", "headers": [], "query_string": b""}

    async def measure(app):
        start = time.perf_counter()
        for _ in range(100):
            result = await exchange(app, scope)
            assert result[0]["status"] == 200
        return time.perf_counter() - start

    plain = asyncio.run(measure(ASGIHandler()))
    observed = asyncio.run(measure(app))
    print(f"Real health ASGI 100 exchanges: plain={plain:.6f}s observed={observed:.6f}s")
    assert app.active == 0
    assert "pending_asgi" not in caplog.text


def test_real_progress_exact_route_activity(admin_client):
    app = HTTPAdmission(ASGIHandler(), max_active=4)

    async def run():
        incoming = asyncio.Queue()
        observations = []
        messages = []

        async def send(message):
            observations.append((app.active, len(app.pending)))
            messages.append(message)

        scope = {
            "type": "http",
            "method": "GET",
            "path": "/progress.json",
            "query_string": b"",
            "headers": [
                (b"host", b"admin.archivebox.localhost"),
                (b"cookie", admin_client.cookies.output(header="", sep=";").strip().encode()),
            ],
        }
        await incoming.put({"type": "http.request", "body": b"", "more_body": False})
        await app(scope, incoming.get, send)
        assert messages[0]["status"] == 200
        assert observations and all(row == (1, 0) for row in observations)
        assert app.active == 0

    asyncio.run(run())
