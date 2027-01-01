"""Real Django ASGI exchanges with controlled transport and filesystem waits."""

import asyncio
import json
import logging
import threading
import time
from urllib.parse import urlsplit

import pytest
from asgiref.testing import ApplicationCommunicator
from django.test import override_settings

from django.core.handlers.asgi import ASGIHandler
from archivebox.core.snapshot_timing import SnapshotTiming
from archivebox.core.routes_util import build_snapshot_url
from archivebox.core.views import _build_snapshot_response

pytestmark = pytest.mark.django_db(transaction=True)


def snapshot_scope(snapshot):
    snapshot.config = {**snapshot.config, "PERMISSIONS": "public"}
    snapshot.save(update_fields=["config"])
    path = snapshot.output_dir / "payload.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("real output bytes")
    route = urlsplit(build_snapshot_url(str(snapshot.pk), "payload.txt"))
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "https",
        "path": route.path,
        "raw_path": route.path.encode(),
        "query_string": b"raw=1&private-marker=never-log",
        "headers": [(b"host", route.netloc.encode())],
        "server": ("127.0.0.1", 443),
        "client": ("127.0.0.1", 12345),
    }


async def exchange(observer, scope, body_delay: float = 0):
    client = ApplicationCommunicator(observer, scope)
    assert not client.future.done()
    if body_delay:
        await asyncio.sleep(body_delay)
    await client.send_input({"type": "http.request", "body": b"", "more_body": False})
    messages = []
    while True:
        message = await client.receive_output(timeout=5)
        messages.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body", False):
            break
    await client.wait(timeout=5)
    return messages


def records(caplog):
    return [
        json.loads(r.getMessage().removeprefix("Snapshot phases ")) for r in caplog.records if r.name == "archivebox.core.snapshot_timing"
    ]


def test_real_asgi_receive_wait_and_disabled_response_equivalence(snapshot, caplog):
    scope = snapshot_scope(snapshot)
    observer = SnapshotTiming(ASGIHandler())
    caplog.set_level(logging.INFO, logger="archivebox.core.snapshot_timing")
    with override_settings(SNAPSHOT_PHASE_TIMING=False):
        plain = asyncio.run(exchange(observer, scope, body_delay=1.05))
    assert not records(caplog)
    with override_settings(SNAPSHOT_PHASE_TIMING=True):
        measured = asyncio.run(exchange(observer, scope, body_delay=1.05))
    assert plain[0]["status"] == measured[0]["status"] == 200
    # Existing view timing varies naturally, not response semantics/caching.
    headers = lambda messages: {k: v for k, v in messages[0]["headers"] if k.lower() != b"server-timing"}
    assert headers(plain) == headers(measured)
    assert b"".join(m.get("body", b"") for m in plain) == b"".join(m.get("body", b"") for m in measured) == b"real output bytes"
    record = records(caplog)[0]
    assert record["phase_ms"]["timezone_entry"] >= 1000
    assert record["phase_ms"]["snapshot_built"] >= record["phase_ms"]["snapshot_entry"]
    assert record["phase_ms"]["body_sent"] >= record["phase_ms"]["headers_sent"]
    assert "never-log" not in str(record) and str(snapshot.pk) not in str(record)
    with override_settings(SNAPSHOT_PHASE_TIMING=True):
        asyncio.run(exchange(observer, scope, body_delay=1.05))
    assert len(records(caplog)) == 1  # One slow record/minute, not per request.


def test_real_snapshot_view_wait_attribution(snapshot, caplog):
    scope = snapshot_scope(snapshot)
    observer = SnapshotTiming(ASGIHandler())
    caplog.set_level(logging.INFO, logger="archivebox.core.snapshot_timing")

    def delay_real_view(frame, event, arg):
        if event == "call" and frame.f_code is _build_snapshot_response.__code__:
            time.sleep(1.05)

    previous = threading.getprofile()
    threading.setprofile(delay_real_view)
    try:
        with override_settings(SNAPSHOT_PHASE_TIMING=True):
            messages = asyncio.run(exchange(observer, scope))
    finally:
        threading.setprofile(previous)
    assert messages[0]["status"] == 200
    phases = records(caplog)[0]["phase_ms"]
    assert phases["snapshot_built"] - phases["snapshot_entry"] >= 1000
    assert phases["snapshot_entry"] >= phases["timezone_entry"]


def test_real_asgi_disconnect_and_cancel_without_headers(snapshot, caplog):
    scope = snapshot_scope(snapshot)
    caplog.set_level(logging.INFO, logger="archivebox.core.snapshot_timing")

    async def disconnect(cancel):
        client = ApplicationCommunicator(SnapshotTiming(ASGIHandler()), scope)
        assert not client.future.done()
        await asyncio.sleep(1.05)
        if cancel:
            client.future.cancel()
        else:
            await client.send_input({"type": "http.disconnect"})
        await client.wait(timeout=5)
        assert client.output_queue.empty()

    with override_settings(SNAPSHOT_PHASE_TIMING=True):
        asyncio.run(disconnect(False))
        asyncio.run(disconnect(True))
    assert [r["outcome"] for r in records(caplog)] == ["no_response", "cancelled"]


def test_real_asgi_error_propagates_without_logging_payload(snapshot, caplog):
    scope = snapshot_scope(snapshot)
    scope["headers"].append((b"invalid-asgi-private-marker", None))
    caplog.set_level(logging.INFO, logger="archivebox.core.snapshot_timing")
    with override_settings(SNAPSHOT_PHASE_TIMING=True), pytest.raises(AttributeError):
        asyncio.run(exchange(SnapshotTiming(ASGIHandler()), scope, body_delay=1.05))
    record = records(caplog)[0]
    assert record["outcome"] == "error"
    assert record["status"] is None
    assert "invalid-asgi-private-marker" not in str(record)


def test_disabled_observer_takes_no_phase_clocks(snapshot):
    import sys

    from archivebox.core import snapshot_timing

    scope = snapshot_scope(snapshot)
    observer = SnapshotTiming(ASGIHandler())
    clocks = []

    def observe_clock_calls(frame, event, arg):
        if event == "c_call" and arg is snapshot_timing.perf_counter and frame.f_globals.get("__name__") == snapshot_timing.__name__:
            clocks.append(frame.f_code.co_name)

    previous = sys.getprofile()
    try:
        sys.setprofile(observe_clock_calls)
        with override_settings(SNAPSHOT_PHASE_TIMING=False):
            messages = asyncio.run(exchange(observer, scope))
    finally:
        sys.setprofile(previous)
    assert messages[0]["status"] == 200
    assert not clocks


@pytest.mark.parametrize("slow_phase", ["body_gap", "body_send", "cleanup"])
def test_snapshot_releases_slot_only_after_the_last_phase(caplog, slow_phase):
    caplog.set_level(logging.INFO, logger="archivebox.core.snapshot_timing")
    body = []

    async def application(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"first", "more_body": True})
        if slow_phase == "body_gap":
            await asyncio.sleep(1.05)
        await send({"type": "http.response.body", "body": b"last"})
        if slow_phase == "cleanup":
            await asyncio.sleep(1.05)

    async def send(message):
        if message.get("body") == b"last" and slow_phase == "body_send":
            await asyncio.sleep(1.05)
        body.append(message.get("body", b""))

    scope = {"type": "http", "method": "GET", "path": "/web/fixture"}
    with override_settings(SNAPSHOT_PHASE_TIMING=True):
        asyncio.run(SnapshotTiming(application)(scope, None, send))

    assert b"".join(body) == b"firstlast"
    [record] = records(caplog)
    phases = record["phase_ms"]
    assert phases["body_sent"] < 1000 < phases["finished"]
    elapsed = {
        "body_gap": record["longest_body_gap_ms"],
        "body_send": record["longest_body_send_ms"],
        "cleanup": phases["finished"] - phases["response_sent"],
    }
    assert elapsed[slow_phase] >= 1000
    assert all(ms < 1000 for phase, ms in elapsed.items() if phase != slow_phase)
