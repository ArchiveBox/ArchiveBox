# ci-workers: 2
# Reserve CPU for real Supervisor and Uvicorn startup on the test runner.
"""Directory ZIPs release their real file handles when HTTP clients leave."""

from collections.abc import Generator
from archivebox.tests import streaming_content, async_streaming_content
from typing import cast
from django.http import StreamingHttpResponse
import hashlib
import os
import time
import zipfile
from pathlib import Path

import psutil
import pytest
import requests
from django.test import RequestFactory

from archivebox.core.models import Snapshot
from archivebox.core.routes_util import get_snapshot_host
from archivebox.crawls.models import Crawl
from archivebox.misc.serve_static import serve_static_with_byterange_support
from archivebox.tests.test_orm_helpers import use_archivebox_db


@pytest.mark.django_db(transaction=True)
def test_uvicorn_zip_has_bounded_memory_and_releases_source_file(archivebox_daemon_server, tmp_path):
    # Observe the serving process's file descriptors and RSS, not a manager
    # which delegates the download to unobserved child workers.
    server = archivebox_daemon_server(SEARCH_BACKEND_ENGINE="sqlite", BASE_URL="http://archivebox.localhost", WEB_CONCURRENCY="1")
    state = server.wait_for_workers(("worker_uvicorn",))
    uvicorn = psutil.Process(state["worker_uvicorn"]["pid"])
    with use_archivebox_db(server.data_dir):
        crawl = Crawl.objects.create(urls="https://example.com/zip-download", status="sealed", retry_at=None)
        snapshot = Snapshot.objects.create(
            crawl=crawl,
            url="https://example.com/zip-download",
            status="sealed",
            retry_at=None,
            config={"PERMISSIONS": "public"},
        )
        snapshot_id = str(snapshot.id)
        payload = snapshot.output_dir / "staticfile" / "payload.bin"
    payload.parent.mkdir(parents=True)
    # Incompressible bytes exceed both socket buffers and the memory allowance;
    # compressible input would hide whole-ZIP buffering under ASGI.
    digest = hashlib.sha256()
    with payload.open("wb") as output:
        for _ in range(64):
            chunk = os.urandom(1024 * 1024)
            output.write(chunk)
            digest.update(chunk)
    host = get_snapshot_host(snapshot_id, overrides={"BASE_URL": "http://archivebox.localhost"})
    url = f"http://127.0.0.1:{server.port}/staticfile/?download=zip"
    with requests.Session() as client:
        client.trust_env = False
        warm = client.get(
            f"{url.removesuffix('?download=zip')}payload.bin?raw=1",
            headers={"Host": host, "Range": "bytes=0-65535"},
            timeout=15,
        )
        assert warm.status_code == 206
        with payload.open("rb") as source:
            assert warm.content == source.read(65536)
        baseline = uvicorn.memory_info().rss
        peak_growth = 0
        for _ in range(3):
            with client.get(url, headers={"Host": host}, stream=True, timeout=15) as response:
                assert response.status_code == 200
                assert response.headers["Content-Type"] == "application/zip"
                # Keep the generator alive: discarding it closes urllib3's socket
                # immediately, before we can observe the server's open source file.
                chunks = response.iter_content(64 * 1024)
                assert next(chunks).startswith(b"PK")
                assert not response.raw.closed, "ZIP connection closed before the deliberate disconnect"
                # A stalled real TCP reader must not make Django consume the
                # entire synchronous ZIP iterator. Use the raw-download test's
                # 16 MiB fixed-overhead allowance for this 64 MiB payload.
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    peak_growth = max(peak_growth, uvicorn.memory_info().rss - baseline)
                    assert peak_growth < 16 * 1024 * 1024
                    time.sleep(0.05)
                assert str(payload) in {entry.path for entry in uvicorn.open_files()}
                health = client.get(f"http://127.0.0.1:{server.port}/health/", timeout=5)
                assert health.status_code == 200
                assert health.content == b"OK"
            assert isinstance(chunks, Generator)
            chunks.close()
            deadline = time.monotonic() + 5
            while str(payload) in {entry.path for entry in uvicorn.open_files()}:
                assert time.monotonic() < deadline, "Disconnected ZIP download kept its source file open"
                time.sleep(0.05)

        saved_zip = tmp_path / "download.zip"
        with client.get(url, headers={"Host": host}, stream=True, timeout=15) as response, saved_zip.open("wb") as output:
            assert response.status_code == 200
            assert response.headers["Content-Type"] == "application/zip"
            for chunk in response.iter_content(64 * 1024):
                output.write(chunk)
                peak_growth = max(peak_growth, uvicorn.memory_info().rss - baseline)
                assert peak_growth < 16 * 1024 * 1024
        with zipfile.ZipFile(saved_zip) as archive:
            assert archive.namelist() == ["staticfile/payload.bin"]
            assert archive.getinfo("staticfile/payload.bin").file_size == payload.stat().st_size
            with archive.open("staticfile/payload.bin") as source:
                assert isinstance(source, zipfile.ZipExtFile)
                assert hashlib.file_digest(source, "sha256").digest() == digest.digest()
            assert archive.testzip() is None
        print(f"ZIP payload={payload.stat().st_size} bytes; peak worker RSS growth={peak_growth} bytes")


@pytest.mark.parametrize("use_async_stream", [False, True])
def test_directory_zip_does_not_start_work_before_body_consumption(tmp_path: Path, use_async_stream: bool):
    import threading

    root = tmp_path / "unconsumed-export"
    root.mkdir()
    (root / "payload.bin").write_bytes(os.urandom(2 * 1024 * 1024))
    request = RequestFactory().get("/?download=zip")
    if use_async_stream:
        setattr(request, "scope", {"type": "http"})
    before = set(threading.enumerate())
    response = serve_static_with_byterange_support(request, "", document_root=root, show_indexes=True)
    try:
        # A sync view can finish constructing its response after the ASGI
        # caller has disconnected. Its response never reaches send_response or
        # response.close(), so construction must not start an orphan producer.
        producers = [thread for thread in threading.enumerate() if thread not in before and thread.name.startswith("zip-stream-")]
        assert not producers, "Unconsumed ZIP response started background work with no body consumer"
    finally:
        response.close()
        for thread in threading.enumerate():
            if thread not in before and thread.name.startswith("zip-stream-"):
                thread.join(timeout=2)


@pytest.mark.parametrize("use_async_stream", [False, True])
@pytest.mark.parametrize("read_first_chunk", [False, True])
def test_directory_zip_close_stops_producer(tmp_path: Path, use_async_stream: bool, read_first_chunk: bool):
    import asyncio
    import threading

    root = tmp_path / "cancelled-export"
    root.mkdir()
    # Incompressible real bytes keep the bounded producer queue full when an
    # active download is abandoned. Unconsumed responses must start no work.
    (root / "payload.bin").write_bytes(os.urandom(2 * 1024 * 1024))
    request = RequestFactory().get("/?download=zip")
    if use_async_stream:
        setattr(request, "scope", {"type": "http"})
    before = set(threading.enumerate())
    response = serve_static_with_byterange_support(request, "", document_root=root, show_indexes=True)
    producers = [thread for thread in threading.enumerate() if thread not in before and thread.name.startswith("zip-stream-")]
    assert not producers
    assert cast(StreamingHttpResponse, response).is_async is use_async_stream
    try:
        if read_first_chunk:
            if use_async_stream:

                async def read_and_close():
                    iterator = async_streaming_content(response)
                    assert (await anext(iterator)).startswith(b"PK")
                    producers.extend(
                        thread for thread in threading.enumerate() if thread not in before and thread.name.startswith("zip-stream-")
                    )
                    response.close()
                    await iterator.aclose()

                asyncio.run(read_and_close())
            else:
                assert next(iter(streaming_content(response))).startswith(b"PK")
                producers.extend(
                    thread for thread in threading.enumerate() if thread not in before and thread.name.startswith("zip-stream-")
                )
            assert len(producers) == 1
        response.close()
        for producer in producers:
            producer.join(timeout=2)
            assert not producer.is_alive(), "Closed ZIP response retained its producer thread and queued output"
    finally:
        response.close()


@pytest.mark.parametrize("use_async_stream", [False, True])
def test_directory_zip_complete_stream_preserves_bytes(tmp_path: Path, use_async_stream: bool):
    import asyncio
    import io
    import zipfile

    root = tmp_path / "complete-export"
    root.mkdir()
    content = os.urandom(256 * 1024)
    (root / "payload.bin").write_bytes(content)
    request = RequestFactory().get("/?download=zip")
    if use_async_stream:
        setattr(request, "scope", {"type": "http"})
    response = serve_static_with_byterange_support(request, "", document_root=root, show_indexes=True)
    try:
        if use_async_stream:

            async def collect():
                return b"".join([chunk async for chunk in async_streaming_content(response)])

            body = asyncio.run(collect())
        else:
            body = b"".join(streaming_content(response))
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            assert archive.namelist() == ["complete-export/payload.bin"]
            assert archive.read("complete-export/payload.bin") == content
            assert archive.testzip() is None
    finally:
        response.close()


def test_disconnected_zip_stops_walking_empty_directories(tmp_path):
    import asyncio
    import threading

    from archivebox.misc.serve_static import _resolve_contained_path

    root = tmp_path / "empty-directories"
    root.mkdir()
    for index in range(32):
        (root / str(index)).mkdir()
    request = RequestFactory().get("/?download=zip")
    setattr(request, "scope", {"type": "http"})
    response = serve_static_with_byterange_support(request, "", document_root=root, show_indexes=True)

    async def run():
        loop = asyncio.get_running_loop()
        walking = asyncio.Event()
        resume = threading.Event()
        visited = []

        def observe(frame, event, _arg):
            if event == "call" and frame.f_code is _resolve_contained_path.__code__:
                visited.append(threading.current_thread())
                if len(visited) == 1:
                    loop.call_soon_threadsafe(walking.set)
                    resume.wait(timeout=10)

        previous = threading.getprofile()
        threading.setprofile(observe)
        chunks = async_streaming_content(response)
        reading = asyncio.ensure_future(anext(chunks))
        try:
            await asyncio.wait_for(walking.wait(), timeout=5)
            response.close()
            with pytest.raises(StopAsyncIteration):
                await asyncio.wait_for(reading, timeout=1)
            resume.set()
            await asyncio.to_thread(visited[0].join, 2)
            assert not visited[0].is_alive()
            # Empty/denied entries produce no ZIP writes. Queue shutdown alone
            # cannot cancel this real filesystem traversal after disconnect.
            assert len(visited) == 1, "Disconnected ZIP kept walking directory metadata"
        finally:
            resume.set()
            response.close()
            threading.setprofile(previous)
            await asyncio.gather(reading, return_exceptions=True)
            await chunks.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("close_while_waiting", [False, True])
def test_waiting_directory_zip_does_not_block_raw_file_reads(tmp_path: Path, close_while_waiting: bool):
    import asyncio
    import threading
    from concurrent.futures import ThreadPoolExecutor

    root = tmp_path / "waiting-zip"
    root.mkdir()
    payload = b"archive file read concurrently with ZIP"
    (root / "payload.bin").write_bytes(payload)

    factory = RequestFactory()
    zip_request = factory.get("/?download=zip")
    raw_request = factory.get("/payload.bin?raw=1")
    setattr(zip_request, "scope", {"type": "http"})
    setattr(raw_request, "scope", {"type": "http"})
    archive = serve_static_with_byterange_support(zip_request, "", document_root=root, show_indexes=True)
    raw = serve_static_with_byterange_support(raw_request, "payload.bin", document_root=root, show_indexes=True)
    assert cast(StreamingHttpResponse, archive).is_async and cast(StreamingHttpResponse, raw).is_async

    async def run():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        producer_started = asyncio.Event()
        finish_write = threading.Event()

        def delay_zip_io(frame, event, _arg):
            if event == "call" and frame.f_code is zipfile.ZipFile.write.__code__:
                loop.call_soon_threadsafe(producer_started.set)
                finish_write.wait(timeout=10)

        zip_chunks = async_streaming_content(archive)
        raw_chunks = async_streaming_content(raw)
        previous = threading.getprofile()
        threading.setprofile(delay_zip_io)
        chunk = asyncio.ensure_future(anext(zip_chunks))
        raw_chunk = None
        closed_waiter = False
        try:
            # Delay the real ZIP writer before it has bytes to offer. Reading a
            # different real file must not have to wait for its executor slot.
            await asyncio.wait_for(producer_started.wait(), timeout=5)
            assert not chunk.done()
            raw_chunk = asyncio.ensure_future(anext(raw_chunks))
            done, _ = await asyncio.wait({raw_chunk}, timeout=1)
            assert raw_chunk in done, "Waiting for ZIP bytes occupied the only file-read executor thread"
            assert raw_chunk.result() == payload
            assert not chunk.done()
            if close_while_waiting:
                archive.close()
                with pytest.raises(StopAsyncIteration):
                    await asyncio.wait_for(chunk, timeout=1)
                closed_waiter = True
        finally:
            finish_write.set()
            threading.setprofile(previous)
            if not closed_waiter:
                assert (await asyncio.wait_for(chunk, timeout=5)).startswith(b"PK")
            if raw_chunk is not None:
                await asyncio.wait_for(raw_chunk, timeout=5)
            archive.close()
            raw.close()
            await zip_chunks.aclose()
            await raw_chunks.aclose()

    asyncio.run(run())
