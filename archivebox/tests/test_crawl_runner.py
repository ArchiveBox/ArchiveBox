from archivebox.tests import require
import asyncio
import json
from importlib.resources import files
from pathlib import Path
import sys
import subprocess

import pytest
from asgiref.sync import async_to_sync, sync_to_async

from abx_dl.events import CrawlCleanupEvent, CrawlCompletedEvent, CrawlSetupEvent, CrawlStartEvent
from abx_dl.orchestrator import create_bus
from django_abxbus import run_event_now

from archivebox.tests.conftest import install_real_binary, resolve_abxpkg_binary_env

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("replacement_mb", [4, 64])
@pytest.mark.parametrize("first_done", ["lighter", "replacement"])
def test_runner_relearns_capture_cost_while_slots_refill(crawl, replacement_mb, first_done):
    from archivebox.config.common import get_config
    from archivebox.crawls.algorithm_urls_all_at_once import AlgorithmURLsAllAtOnce
    from archivebox.workers.runner import CrawlRunner, resource_admission

    runner = CrawlRunner(crawl)
    algorithm = AlgorithmURLsAllAtOnce({}, depth=0, window=2, config=get_config(crawl=crawl))
    runner.algorithm = algorithm
    previous = resource_admission.observed_task_cost
    children = {}

    async def start(name, size):
        child = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import sys; data=bytearray(int(sys.argv[1])); print(len(data), flush=True); sys.stdin.read()",
            str(size),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        children[name] = child

        async def wait_for_child():
            await child.wait()

        runner.tasks[name] = asyncio.create_task(wait_for_child())
        assert child.stdout is not None
        assert (await asyncio.wait_for(child.stdout.readline(), 10)).strip() == str(size).encode()
        growth = await runner._observe_task_memory()
        assert growth
        return growth

    async def finish(name):
        child = children[name]
        assert child.stdin is not None
        child.stdin.close()
        await asyncio.wait_for(runner.tasks.pop(name), 10)
        assert child.returncode == 0
        del children[name]
        algorithm.finishing.discard(name)
        runner._finish_warmup_task(name)

    async def measure():
        try:
            runner._memory_baseline = resource_admission.process_tree_memory()
            assert runner._memory_baseline
            resource_admission.observed_task_cost = None
            peak = await start("heavy", 96 * 1024 * 1024)
            await finish("heavy")
            assert runner._observed_task_cost == peak
            # With continuous work a replacement is already running when
            # the capture responsible for the previous peak exits.
            growth = await start("lighter", 32 * 1024 * 1024)
            # The first child still owns its pages after releasing its tab.
            # Its replacement must not inherit the entire process tree's cost.
            algorithm.finishing.add("lighter")
            combined = await start("replacement", replacement_mb * 1024 * 1024)
            assert algorithm.capacity(len(runner.tasks), 2) == (1, 1)
            assert runner._memory_peak_cost == max(growth, combined // 2)
            assert runner._observed_task_cost == peak
            # A download can outlive every capture in the adjacent slot.
            # The measured peak must still update in either completion order.
            remaining = "replacement" if first_done == "lighter" else "lighter"
            await finish(first_done)
            assert not runner.tasks[remaining].done()
            assert growth <= require(runner._observed_task_cost) < peak
            assert resource_admission.observed_task_cost == runner._observed_task_cost
            # Finishing the last sibling without any additional growth gives
            # no new measurement. The idle process tree is already resident.
            learned = runner._observed_task_cost
            await finish(remaining)
            assert runner._observed_task_cost == learned
            assert resource_admission.observed_task_cost == learned

            # A later refill can sample the tail of a capture whose earlier
            # peak was already counted. Do not lower the cost again while
            # its replacement is only starting. A full lighter capture
            # must still bring the estimate down, even with continuous work.
            await start("large", 128 * 1024 * 1024)
            await start("overlap", 8 * 1024 * 1024)
            await finish("large")
            learned = require(runner._observed_task_cost)
            assert learned > 96 * 1024 * 1024
            assert await runner._observe_task_memory()
            await start("next", 8 * 1024 * 1024)
            await finish("overlap")
            assert runner._observed_task_cost == learned
            assert resource_admission.observed_task_cost == learned
            await start("last", 8 * 1024 * 1024)
            await finish("next")
            assert 0 < require(runner._observed_task_cost) < learned
            await finish("last")
        finally:
            for child in children.values():
                if child.returncode is None:
                    child.kill()
                await child.wait()
            resource_admission.observed_task_cost = previous
            await runner.bus.destroy(clear=False)

    asyncio.run(measure())


def test_runner_measures_active_growth_without_crediting_idle_memory(crawl):
    from archivebox.workers.runner import CrawlRunner, resource_admission

    runner = CrawlRunner(crawl)
    baseline = resource_admission.process_tree_memory()
    assert baseline is not None
    runner._memory_baseline = baseline
    child = subprocess.Popen(
        [sys.executable, "-c", "import sys; data = bytearray(64 * 1024 * 1024); print(len(data), flush=True); sys.stdin.read()"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == str(64 * 1024 * 1024)
        active_memory = async_to_sync(runner._observe_task_memory)()
        assert active_memory is not None
        assert active_memory > 32 * 1024 * 1024
        assert runner._memory_peak_cost == active_memory
        assert resource_admission.slots_for_headroom(2, 1, active_memory, active_memory, active_memory=active_memory) == 1
        # Reproduce a heavy capture followed by a lighter one. The runner
        # must keep the full new peak, but an old spike should not block two
        # captures for many batches after that memory was returned.
        previous = resource_admission.observed_task_cost
        try:
            resource_admission.observed_task_cost = None
            runner._finish_warmup_task("heavy")
            assert resource_admission.observed_task_cost == active_memory
            require(child.stdin).close()
            assert child.wait(timeout=10) == 0
            runner._memory_peak_cost = 0
            smaller = subprocess.Popen(
                [sys.executable, "-c", "import sys; data = bytearray(16 * 1024 * 1024); print(len(data), flush=True); sys.stdin.read()"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
            )
            try:
                assert smaller.stdout is not None
                assert smaller.stdout.readline().strip() == str(16 * 1024 * 1024)
                growth = async_to_sync(runner._observe_task_memory)()
                assert growth is not None and 0 < growth < active_memory
                runner._finish_warmup_task("lighter")
                learned = resource_admission.observed_task_cost
                assert learned is not None and growth <= learned < active_memory
                assert resource_admission.slots_for_headroom(2, 0, learned, active_memory + growth) == 2
            finally:
                assert smaller.stdin is not None
                smaller.stdin.close()
                assert smaller.wait(timeout=10) == 0
        finally:
            resource_admission.observed_task_cost = previous
        # Starting overlapping captures invalidates the isolated baseline. Do
        # not credit the whole runner/browser footprint as active allocation.
        runner._memory_baseline = None
        assert async_to_sync(runner._observe_task_memory)() is None
    finally:
        assert child.stdin is not None
        child.stdin.close()
        assert child.wait(timeout=10) == 0
        asyncio.run(runner.bus.destroy(clear=False))


@pytest.mark.django_db(transaction=True)
def test_snapshot_preflight_keeps_database_on_orm_thread_and_preparation_closes_its_connection(crawl):
    from threading import current_thread
    from django.db.backends.signals import connection_created
    from archivebox.core.models import Snapshot
    from archivebox.workers.runner import CrawlRunner

    snapshot = Snapshot.objects.create(crawl=crawl, url="https://www.python.org/about/", status="queued")
    runner = CrawlRunner(crawl)
    owner = current_thread()
    workers = []

    def opened(**kwargs):
        if current_thread() is not owner:
            workers.append(kwargs["connection"])

    try:
        async_to_sync(runner.load)()
        # async_to_sync runs Django's thread-sensitive work on this thread.
        # Resolving the output path must not reconnect from asyncio's file pool.
        connection_created.connect(opened)
        payload = async_to_sync(runner.snapshot_service.load_snapshot_payload)(str(snapshot.id), prepare=False)
        assert payload.output_dir == str(snapshot.output_dir)
        assert not workers
        # The actual preparation checks permissions.
        # Its connection must not leak into the next job on the pool.
        prepared = async_to_sync(asyncio.to_thread)(payload.prepare)
        assert payload.output_dir == prepared.output_dir
        assert workers and all(db.connection is None for db in workers)
    finally:
        connection_created.disconnect(opened)
        asyncio.run(runner.bus.destroy(clear=False))


@pytest.mark.django_db(transaction=True)
def test_snapshot_payload_keeps_unbounded_content_out_of_hook_environment():
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.crawls.models import Crawl
    from archivebox.core.models import Snapshot
    from archivebox.workers.runner import CrawlRunner

    title = "界" * 70000 + " $(touch injected) `touch injected`"
    crawl = Crawl.objects.create(urls="https://example.com", created_by_id=get_or_create_system_user_pk())
    snapshot = Snapshot.objects.create(url="https://example.com", title=title, depth=4, crawl=crawl)
    snapshot.save_tags(["tag with spaces", "tag;not-a-command"])
    # Legacy collections may contain titles larger than current model normalization allows.
    Snapshot.objects.filter(id=snapshot.id).update(title=title)
    runner = CrawlRunner(crawl)
    try:
        async_to_sync(runner.load)()
        payload = async_to_sync(runner.snapshot_service.load_snapshot_payload)(str(snapshot.id))
        context = json.loads(payload.config["EXTRA_CONTEXT"])
        assert context == {"snapshot_id": str(snapshot.id)}
        assert payload.snapshot.title == title
        assert payload.snapshot.depth == 4
        snapshot.refresh_from_db()
        assert snapshot.title == title
        assert set(snapshot.tags.values_list("name", flat=True)) == {"tag with spaces", "tag;not-a-command"}
    finally:
        asyncio.run(runner.bus.destroy(clear=False))


@pytest.mark.django_db(transaction=True)
def test_crawl_runner_creates_progress_reporter_without_a_tty(crawl):
    from archivebox.workers.runner import CrawlRunner

    runner = CrawlRunner(crawl, selected_plugins=[])
    asyncio.run(runner.run())

    assert runner._live_ui is not None
    assert runner._live_ui.interactive_tty is False


@pytest.mark.django_db(transaction=True)
def test_cancelled_crawl_projection_emits_abort_event_from_runner_bus():
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.crawls.models import Crawl
    from archivebox.core.models import Snapshot
    from archivebox.workers.runner import CrawlRunner
    from abx_dl.events import CrawlAbortEvent, CrawlEvent

    crawl = Crawl.objects.create(
        urls="https://example.com",
        created_by_id=get_or_create_system_user_pk(),
    )
    snapshot = Snapshot.objects.create(
        url="https://example.com",
        crawl=crawl,
        status=Snapshot.StatusChoices.STARTED,
    )
    crawl_output_dir = str(crawl.output_dir)
    runner = CrawlRunner(crawl)

    async def run() -> CrawlAbortEvent | None:
        abort_event_holder: dict[str, CrawlAbortEvent | None] = {"event": None}

        async def on_CrawlEvent(event: CrawlEvent) -> None:
            await sync_to_async(Crawl.objects.filter(id=crawl.id).update, thread_sensitive=True)(
                status=Crawl.StatusChoices.SEALED,
                retry_at=None,
            )
            await runner.watch_for_cancelled_crawl(event, poll_interval=0)
            abort_event = await runner.bus.find(CrawlAbortEvent, child_of=event, past=True, future=1.0)
            abort_event_holder["event"] = abort_event if isinstance(abort_event, CrawlAbortEvent) else None

        runner.bus.on(CrawlEvent, on_CrawlEvent)
        await runner.bus.emit(
            CrawlEvent(
                url=snapshot.url,
                snapshot_id=str(snapshot.id),
                output_dir=crawl_output_dir,
            ),
        ).now()
        await runner.bus.wait_until_idle()
        return abort_event_holder["event"]

    abort_event = asyncio.run(run())

    assert abort_event is not None


@pytest.mark.django_db(transaction=True)
def test_snapshot_payload_uses_crawl_chrome_dirs_by_default():
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.crawls.models import Crawl
    from archivebox.core.models import Snapshot
    from archivebox.personas.models import Persona
    from archivebox.workers.runner import CrawlRunner

    persona = Persona(name="RuntimePersona")
    persona.save()
    crawl = Crawl(
        urls="https://example.com",
        persona_id=persona.id,
        created_by_id=get_or_create_system_user_pk(),
    )
    crawl.save()
    snapshot = Snapshot(url="https://example.com", crawl=crawl)
    snapshot.save()
    other_snapshot = Snapshot(url="https://example.org", crawl=crawl)
    other_snapshot.save()

    runner = CrawlRunner(crawl)
    async_to_sync(runner.load)()
    crawl_downloads_sentinel = persona.runtime_downloads_dir_for_crawl(crawl) / "keep.txt"
    crawl_downloads_sentinel.write_text("keep")
    payload = async_to_sync(runner.snapshot_service.load_snapshot_payload)(str(snapshot.id))
    other_payload = async_to_sync(runner.snapshot_service.load_snapshot_payload)(str(other_snapshot.id))
    config = payload.config
    other_config = other_payload.config

    personas_dir = Path(config["PERSONAS_DIR"])
    other_personas_dir = Path(other_config["PERSONAS_DIR"])
    assert personas_dir == persona.local_runtime_root_for_crawl(crawl).parent
    assert not personas_dir.is_relative_to(crawl.output_dir)
    assert not personas_dir.is_symlink()
    assert not (crawl.output_dir / ".persona").exists()
    assert not (crawl.output_dir / ".persona").is_symlink()
    assert personas_dir == other_personas_dir
    assert (personas_dir / config["ACTIVE_PERSONA"] / "chrome_profile").samefile(persona.runtime_profile_dir_for_crawl(crawl))
    assert (personas_dir / config["ACTIVE_PERSONA"] / "chrome_downloads").samefile(persona.runtime_downloads_dir_for_crawl(crawl))
    assert crawl_downloads_sentinel.read_text() == "keep"
    assert config["ACTIVE_PERSONA"] == "RuntimePersona"
    assert Path(config["CRAWL_DIR"]) == crawl.output_dir
    assert Path(config["SNAP_DIR"]) == snapshot.output_dir


@pytest.mark.django_db(transaction=True)
def test_snapshot_payload_uses_snapshot_chrome_dirs_when_snapshot_isolated():
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.crawls.models import Crawl
    from archivebox.core.models import Snapshot
    from archivebox.personas.models import Persona
    from archivebox.workers.runner import CrawlRunner

    persona = Persona(name="SnapshotRuntimePersona")
    persona.save()
    crawl = Crawl(
        urls="https://example.com\nhttps://example.org",
        persona_id=persona.id,
        created_by_id=get_or_create_system_user_pk(),
        config={"CHROME_ISOLATION": "snapshot"},
    )
    crawl.save()
    snapshot = Snapshot(url="https://example.com", crawl=crawl)
    snapshot.save()
    other_snapshot = Snapshot(url="https://example.org", crawl=crawl)
    other_snapshot.save()

    runner = CrawlRunner(crawl)
    async_to_sync(runner.load)()
    payload = async_to_sync(runner.snapshot_service.load_snapshot_payload)(str(snapshot.id))
    other_payload = async_to_sync(runner.snapshot_service.load_snapshot_payload)(str(other_snapshot.id))
    config = payload.config
    other_config = other_payload.config

    personas_dir = Path(config["PERSONAS_DIR"])
    other_personas_dir = Path(other_config["PERSONAS_DIR"])
    local_snapshots = persona.local_runtime_root_for_crawl(crawl).parent.parent / "snapshots"
    assert personas_dir == local_snapshots / str(snapshot.id) / ".persona"
    assert other_personas_dir == local_snapshots / str(other_snapshot.id) / ".persona"
    assert not personas_dir.is_relative_to(snapshot.output_dir)
    assert not other_personas_dir.is_relative_to(other_snapshot.output_dir)
    assert not personas_dir.is_symlink()
    assert not other_personas_dir.is_symlink()
    for snap in (snapshot, other_snapshot):
        assert not (snap.output_dir / ".persona").exists()
        assert not (snap.output_dir / ".persona").is_symlink()
    assert personas_dir != other_personas_dir
    assert (personas_dir / config["ACTIVE_PERSONA"] / "chrome_profile").samefile(persona.runtime_profile_dir_for_snapshot(snapshot))
    assert (personas_dir / config["ACTIVE_PERSONA"] / "chrome_downloads").samefile(persona.runtime_downloads_dir_for_snapshot(snapshot))
    assert Path(config["CRAWL_DIR"]) == crawl.output_dir
    assert Path(config["SNAP_DIR"]) == snapshot.output_dir


@pytest.mark.django_db(transaction=True)
def test_ensure_background_runner_does_not_start_duplicate_orchestrator():
    import os
    from datetime import datetime

    import psutil
    from archivebox.machine.models import Machine, Process
    from archivebox.workers.runner import ensure_background_runner
    from archivebox.workers.supervisord_util import supervisord
    from django.utils import timezone

    supervisord().stop_existing_supervisord_process()
    assert supervisord().get_existing_supervisord_process(quiet=True) is None
    os_proc = psutil.Process(os.getpid())
    process = Process.objects.create(
        machine=Machine.current(),
        process_type=Process.TypeChoices.ORCHESTRATOR,
        status=Process.StatusChoices.RUNNING,
        pid=os.getpid(),
        started_at=datetime.fromtimestamp(os_proc.create_time(), tz=timezone.get_current_timezone()),
        timeout=1,
    )

    assert ensure_background_runner() is False
    process.refresh_from_db()
    assert process.status == Process.StatusChoices.RUNNING


@pytest.mark.django_db(transaction=True)
def test_ensure_background_runner_does_not_spawn_runner_without_supervisord():
    from archivebox.workers.runner import ensure_background_runner
    from archivebox.workers.supervisord_util import supervisord

    supervisord().stop_existing_supervisord_process()
    assert supervisord().get_existing_supervisord_process(quiet=True) is None

    assert ensure_background_runner() is False
    assert supervisord().get_existing_supervisord_process(quiet=True) is None


def test_runner_task_context_clears_inherited_abxbus_handler_context(tmp_path):
    from abx_dl.events import CrawlEvent, MachineEvent
    from abxbus.event_bus import in_handler_context

    bus = create_bus(name="test_runner_task_context_clears_inherited_abxbus_handler_context")
    observations = []

    async def emit_from_runner_task():
        observations.append(("in_handler_context", in_handler_context()))
        machine_event = bus.emit(MachineEvent(config={"TIMEOUT": "30"}, config_type="user"))
        await machine_event.now()
        observations.append(("machine_event_path", bool(machine_event.event_path)))

    async def on_crawl(event):
        assert in_handler_context() is True
        from django_abxbus import task_context

        task = asyncio.create_task(emit_from_runner_task(), context=task_context())
        await task

    bus.on(CrawlEvent, on_crawl)

    async def run_test():
        try:
            await bus.emit(
                CrawlEvent(
                    url="https://example.com",
                    snapshot_id="snapshot-1",
                    output_dir=str(tmp_path),
                ),
            ).now()
            await bus.wait_until_idle()
        finally:
            await bus.destroy()

    asyncio.run(run_test())

    assert observations == [
        ("in_handler_context", False),
        ("machine_event_path", True),
    ]


@pytest.mark.django_db(transaction=True)
def test_snapshot_started_state_keeps_retry_at_lease():
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.crawls.models import Crawl
    from archivebox.core.models import Snapshot
    from django.utils import timezone

    before = timezone.now()
    crawl = Crawl.objects.create(
        urls="https://example.com",
        created_by_id=get_or_create_system_user_pk(),
        status=Crawl.StatusChoices.STARTED,
        retry_at=before,
    )
    snapshot = Snapshot.objects.create(
        url="https://example.com",
        crawl=crawl,
        status=Snapshot.StatusChoices.QUEUED,
        retry_at=before,
    )

    assert snapshot.claim_processing_lock(lock_seconds=60) is True
    snapshot.refresh_from_db()
    assert snapshot.advance_lifecycle() is True

    snapshot.refresh_from_db()
    assert snapshot.status == Snapshot.StatusChoices.STARTED
    assert snapshot.retry_at is not None
    assert snapshot.retry_at > before


def _emit_crawl_event(crawl, event_type, snapshot=None):
    from archivebox.services.crawl_service import CrawlService

    # Resolving the output path can load related models before dispatch.
    event = event_type(url=crawl.urls, snapshot_id=str(snapshot.pk) if snapshot else "", output_dir=str(crawl.output_dir))

    async def dispatch():
        bus = create_bus(name=f"test_crawl_{crawl.pk}")
        try:
            service = CrawlService(bus, crawl_id=str(crawl.pk))
            assert service is not None
            emitted = await run_event_now(bus.emit(event))
            # An unregistered handler could otherwise pass a sealed-crawl test.
            assert len(emitted.event_results) == 1
            assert await emitted.event_result() is None
            await bus.wait_until_idle()
        finally:
            await bus.destroy()

    asyncio.run(dispatch())


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("event_type", [CrawlSetupEvent, CrawlStartEvent])
def test_crawl_start_event_keeps_retry_at_lease(event_type):
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.crawls.models import Crawl
    from archivebox.core.models import Snapshot
    from django.utils import timezone

    before = timezone.now()
    crawl = Crawl.objects.create(
        urls="https://ladybird.org/posts/windows-alpha/",
        created_by_id=get_or_create_system_user_pk(),
        status=Crawl.StatusChoices.QUEUED,
        retry_at=before,
    )
    snapshot = Snapshot.objects.create(
        url=crawl.urls,
        crawl=crawl,
        status=Snapshot.StatusChoices.QUEUED,
        retry_at=before,
    )
    _emit_crawl_event(crawl, event_type, snapshot)
    crawl.refresh_from_db()
    assert crawl.status == Crawl.StatusChoices.STARTED
    assert crawl.retry_at is not None
    assert crawl.retry_at > before


@pytest.mark.django_db(transaction=True)
def test_crawl_start_event_does_not_reschedule_sealed_parent_until_explicit_requeue():
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.crawls.models import Crawl
    from archivebox.core.models import Snapshot
    from django.utils import timezone

    before = timezone.now()
    crawl = Crawl.objects.create(
        urls="https://ladybird.org/posts/windows-alpha/",
        created_by_id=get_or_create_system_user_pk(),
        status=Crawl.StatusChoices.SEALED,
        retry_at=before,
    )
    snapshot = Snapshot.objects.create(
        url=crawl.urls,
        crawl=crawl,
        status=Snapshot.StatusChoices.SEALED,
        retry_at=before,
    )
    _emit_crawl_event(crawl, CrawlStartEvent, snapshot)
    crawl.refresh_from_db()
    snapshot.refresh_from_db()
    # CrawlStartEvent on a sealed parent is a no-op — neither the parent nor
    # its sealed child gets resurrected by the handler.
    assert crawl.status == Crawl.StatusChoices.SEALED
    assert crawl.retry_at == before
    assert snapshot.status == Snapshot.StatusChoices.SEALED
    assert snapshot.retry_at == before

    # The orchestrator's seal-cleanup pass picks the sealed row up via
    # retry_at, runs cleanup, and clears retry_at — that's how the
    # ``retry_at != None`` invariant the handler intentionally preserves
    # eventually drains to ``None``.
    from archivebox.workers.runner import run_due_crawl

    assert run_due_crawl(crawl, lock_seconds=10) is True
    crawl.refresh_from_db()
    assert crawl.status == Crawl.StatusChoices.SEALED
    assert crawl.retry_at is None

    crawl.update_and_requeue(status=Crawl.StatusChoices.QUEUED, retry_at=timezone.now())
    crawl.refresh_from_db()
    assert crawl.status == Crawl.StatusChoices.QUEUED

    _emit_crawl_event(crawl, CrawlStartEvent, snapshot)
    crawl.refresh_from_db()
    assert crawl.status == Crawl.StatusChoices.STARTED
    assert crawl.retry_at is not None
    assert crawl.retry_at > before


@pytest.mark.django_db(transaction=True)
def test_snapshot_queue_selection_is_retry_at_only_for_sealed_maintenance():
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.crawls.models import Crawl
    from archivebox.core.models import Snapshot
    from django.utils import timezone

    now = timezone.now()
    crawl = Crawl.objects.create(
        urls="https://example.com",
        created_by_id=get_or_create_system_user_pk(),
        status=Crawl.StatusChoices.SEALED,
        retry_at=None,
    )
    snapshot = Snapshot.objects.create(
        url="https://example.com",
        crawl=crawl,
        status=Snapshot.StatusChoices.SEALED,
        retry_at=now,
    )

    assert Snapshot.get_queue().filter(id=snapshot.id).exists()


@pytest.mark.django_db(transaction=True)
def test_machine_service_persists_only_derived_config_events(tmp_path, hermetic_lib_dir):
    from abx_dl.events import MachineEvent
    from archivebox.machine.models import Machine
    from archivebox.services.machine_service import MachineService

    machine = Machine.current()
    machine.config = {}
    machine.save(update_fields=["config"])
    secret_config = dict(require(machine.config))
    install_real_binary("wget", machine=machine, binproviders="env,apt,brew")
    resolve_abxpkg_binary_env(hermetic_lib_dir, "wget")
    wget_binary = hermetic_lib_dir / "env" / "bin" / "wget"
    assert wget_binary.is_symlink()

    async def run_test():
        bus = create_bus(name="test_machine_service_persists_only_derived_config_events")
        try:
            MachineService(bus)
            user_event = bus.emit(
                MachineEvent(
                    config={
                        "CHROME_ISOLATION": "snapshot",
                        "CHROME_USER_DATA_DIR": "/tmp/stale-profile",
                    },
                    config_type="user",
                ),
            )
            await run_event_now(user_event)
            derived_event = bus.emit(
                MachineEvent(
                    config={
                        "WGET_BINARY": str(wget_binary),
                        "ABX_INSTALL_CACHE": {"wget": "2026-03-24T00:00:00+00:00"},
                        "ABX_UV_CACHE": "/tmp/uv-cache",
                        "ABX_PNPM_CACHE": "/tmp/pnpm-cache",
                        "CHROME_USER_DATA_DIR": "/tmp/stale-derived-profile",
                    },
                    config_type="derived",
                ),
            )
            await run_event_now(derived_event)
            unset_event = bus.emit(
                MachineEvent(
                    method="unset",
                    key="config/WGET_BINARY",
                    config_type="derived",
                ),
            )
            await run_event_now(unset_event)
            await bus.wait_until_idle()
        finally:
            await bus.destroy()

    asyncio.run(run_test())

    machine.refresh_from_db()
    # User events are dropped (handler ignores non-derived). At the event
    # projector ``machine_service.py`` strips anything that isn't a binary
    # path / install cache — that's the security boundary that stops plugins
    # from rewriting arbitrary user config via events. So CHROME_USER_DATA_DIR
    # from the derived payload is dropped; WGET_BINARY made it in (inside
    # ABXPKG_LIB_DIR) then the unset removed it; ABX_INSTALL_CACHE survives.
    assert machine.config == {
        **secret_config,
        "ABX_INSTALL_CACHE": {"wget": "2026-03-24T00:00:00+00:00"},
        "ABX_PNPM_CACHE": "/tmp/pnpm-cache",
        "ABX_UV_CACHE": "/tmp/uv-cache",
    }


@pytest.mark.django_db(transaction=True)
def test_crawl_runner_uses_real_lib_dir_for_machine_binary_config(tmp_path, hermetic_lib_dir):
    import archivebox.machine.models as machine_models
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.config.common import get_config
    from archivebox.crawls.models import Crawl
    from archivebox.core.models import Snapshot
    from archivebox.machine.models import Machine
    from archivebox.workers.runner import CrawlRunner

    resolved_lib_dir = get_config(include_machine=False).ABXPKG_LIB_DIR
    assert resolved_lib_dir == hermetic_lib_dir, f"ABXPKG_LIB_DIR override not applied: {resolved_lib_dir!r} != {hermetic_lib_dir!r}"

    install_real_binary("wget", binproviders="env,apt,brew")
    resolve_abxpkg_binary_env(resolved_lib_dir, "wget")
    wget_binary = resolved_lib_dir / "env" / "bin" / "wget"
    assert wget_binary.is_symlink()
    external_binary = Path(sys.executable)
    missing_binary = tmp_path / "missing-binary"
    broken_binary = tmp_path / "broken-binary"
    broken_binary.symlink_to(missing_binary)
    assert not missing_binary.exists()
    assert broken_binary.is_symlink() and not broken_binary.exists()

    machine = Machine.current()
    machine.config = {
        "WGET_BINARY": str(wget_binary),
        "YTDLP_BINARY": str(external_binary),
        "CURL_BINARY": str(missing_binary),
        "NODE_BINARY": str(broken_binary),
        "ABX_INSTALL_CACHE": {"wget": "2026-03-24T00:00:00+00:00"},
        "CHROME_ISOLATION": "snapshot",
        "CHROME_USER_DATA_DIR": "/tmp/stale-profile",
    }
    machine.save(update_fields=["config"])
    machine_models.Machine._current = machine

    crawl = Crawl.objects.create(
        urls="https://example.com",
        config={
            "PLUGINS": "__archivebox_test_no_plugins__",
            "CHROME_BINARY": "",
        },
        created_by_id=get_or_create_system_user_pk(),
    )

    runner = CrawlRunner(crawl, show_progress=False)
    asyncio.run(runner.run())

    # Existing external binary overrides survive alongside managed binaries.
    # Missing paths and broken symlinks must not leak into runner config.
    # Machine preferences belong to the resolved settings. Re-emitting
    # them as derived install state would override a crawl or persona.
    assert runner.derived_config == {
        "WGET_BINARY": str(wget_binary),
        "YTDLP_BINARY": str(external_binary),
        "ABX_INSTALL_CACHE": {"wget": "2026-03-24T00:00:00+00:00"},
    }
    machine.refresh_from_db()
    assert machine.config is not None
    assert machine.config["CHROME_ISOLATION"] == runner.base_config["CHROME_ISOLATION"] == "snapshot"
    assert machine.config["CHROME_USER_DATA_DIR"] == "/tmp/stale-profile"
    assert "/tmp/stale-profile" not in runner.base_config.values()
    assert runner.base_config["ABXPKG_LIB_DIR"] == resolved_lib_dir
    assert runner.base_config["CHROME_KEEPALIVE"] is False
    assert runner.selected_plugins == ["__archivebox_test_no_plugins__"]
    assert Snapshot.objects.get(crawl=crawl, url="https://example.com").status == Snapshot.StatusChoices.SEALED


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("snapshot_id_format", ["queued", "compact", "dashed", "uuid"])
def test_crawl_runner_without_capture_hooks_emits_lifecycle_and_seals_crawl(tmp_path, snapshot_id_format):
    from django_abx_model_workers.events import (
        TaskSetAdmissionEvent,
        TaskSetReleaseEvent,
        WorkerCleanupEvent,
    )
    from abx_dl.events import CrawlAbortEvent, CrawlEvent, MachineEvent
    from abx_dl.events import SnapshotCompletedEvent, SnapshotEvent
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.crawls.models import Crawl
    from archivebox.core.models import Snapshot
    from archivebox.workers.runner import CrawlRunner

    crawl = Crawl.objects.create(
        urls="https://example.com",
        config={
            "ABXPKG_LIB_DIR": str(tmp_path / "lib"),
            "CHROME_BINARY": "",
        },
        created_by_id=get_or_create_system_user_pk(),
    )
    snapshot_ids = None
    if snapshot_id_format != "queued":
        from uuid import UUID

        snapshot = Snapshot.objects.create(crawl=crawl, url=crawl.urls)
        uuid = UUID(int=snapshot.id.int)
        snapshot_ids = [{"compact": uuid.hex, "dashed": str(uuid), "uuid": uuid}[snapshot_id_format]]
    runner = CrawlRunner(crawl, snapshot_ids=snapshot_ids, selected_plugins=[])

    seen_events = {
        TaskSetAdmissionEvent: [],
        WorkerCleanupEvent: [],
        TaskSetReleaseEvent: [],
        CrawlAbortEvent: [],
        CrawlEvent: [],
        CrawlSetupEvent: [],
        CrawlStartEvent: [],
        SnapshotEvent: [],
        SnapshotCompletedEvent: [],
        CrawlCleanupEvent: [],
        CrawlCompletedEvent: [],
        MachineEvent: [],
    }
    for event_type, events in seen_events.items():
        runner.bus.on(event_type, lambda event, events=events: events.append(event))

    asyncio.run(runner.run())

    crawl_events = seen_events[CrawlEvent]
    setup_events = seen_events[CrawlSetupEvent]
    start_events = seen_events[CrawlStartEvent]
    snapshot_events = seen_events[SnapshotEvent]
    snapshot_completed_events = seen_events[SnapshotCompletedEvent]
    cleanup_events = seen_events[CrawlCleanupEvent]
    completed_events = seen_events[CrawlCompletedEvent]
    machine_events = seen_events[MachineEvent]

    # The crawl aggregates failures by ancestry. A new root for any task
    # would let its CLI command report success after a failed capture.
    for phase in (TaskSetAdmissionEvent, WorkerCleanupEvent, TaskSetReleaseEvent):
        assert [event.task_set_id for event in seen_events[phase]] == [str(crawl.id)]
    assert not seen_events[CrawlAbortEvent]
    assert len(crawl_events) == 1
    assert len(setup_events) == 1
    assert len(start_events) == 1
    assert len(snapshot_events) == 1
    assert len(snapshot_completed_events) == 1
    assert len(cleanup_events) == 1
    assert len(completed_events) == 1
    assert crawl_events[0].event_parent_id is None
    assert snapshot_events[0].event_parent_id == start_events[0].event_id
    assert snapshot_completed_events[0].event_parent_id == snapshot_events[0].event_id
    assert snapshot_completed_events[0].snapshot_id == snapshot_events[0].snapshot_id
    assert runner.bus.event_is_child_of(setup_events[0], crawl_events[0])
    assert runner.bus.event_is_child_of(start_events[0], crawl_events[0])
    assert runner.bus.event_is_child_of(cleanup_events[0], crawl_events[0])
    assert runner.bus.event_is_child_of(completed_events[0], crawl_events[0])
    assert runner.bus.event_is_child_of(snapshot_events[0], start_events[0])
    assert runner.bus.event_is_child_of(snapshot_completed_events[0], snapshot_events[0])
    user_configs = [event for event in machine_events if event.config_type == "user"]
    assert [event.event_parent_id for event in user_configs] == [None, snapshot_events[0].event_id]

    crawl.refresh_from_db()
    snapshot = Snapshot.objects.get(crawl=crawl)
    assert crawl.status == Crawl.StatusChoices.SEALED
    assert crawl.retry_at is None
    assert snapshot.status == Snapshot.StatusChoices.SEALED
    assert snapshot.retry_at is None
    # Every input representation must reach both preparation and cleanup, not
    # just a terminal event that leaves an empty timestamp or stale manifest.
    assert snapshot.downloaded_at is not None
    record = snapshot.read_index_jsonl()["snapshot"]
    assert record["id"] == str(snapshot.id)
    assert record["status"] == "sealed"
    assert record["downloaded_at"] == snapshot.downloaded_at.isoformat()
    assert snapshot.archiveresult_set.count() == 0


@pytest.mark.django_db(transaction=True)
def test_crawl_runner_fails_one_snapshot_and_still_runs_the_next(tmp_path):
    """A snapshot whose attempt raises must end alone, not take its crawl down.

    The failed crawl was retried and picked the same snapshot first again, so
    one snapshot that failed deterministically stalled the entire crawl.
    """
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.crawls.models import Crawl
    from archivebox.core.models import Snapshot
    from archivebox.workers.runner import CrawlRunner

    crawl = Crawl.objects.create(
        urls="https://example.com/first\nhttps://example.com/broken\nhttps://example.com/next",
        config={
            "ABXPKG_LIB_DIR": str(tmp_path / "lib"),
            "PLUGINS": "__archivebox_test_no_plugins__",
            "CHROME_BINARY": "",
        },
        created_by_id=get_or_create_system_user_pk(),
    )
    first = Snapshot.objects.create(crawl=crawl, url="https://example.com/first", depth=0)
    broken = Snapshot.objects.create(crawl=crawl, url="https://example.com/broken", depth=0)
    following = Snapshot.objects.create(crawl=crawl, url="https://example.com/next", depth=0)
    # A real filesystem failure: the snapshot's output dir path is a file, so
    # its attempt cannot write its index or any hook output.
    broken_output_dir = Path(broken.output_dir)
    broken_output_dir.parent.mkdir(parents=True, exist_ok=True)
    broken_output_dir.write_text("not a directory\n")

    with pytest.raises(RuntimeError, match="1 snapshot attempt\\(s\\) failed"):
        asyncio.run(CrawlRunner(crawl).run())

    for snapshot in (first, broken, following):
        snapshot.refresh_from_db()
    crawl.refresh_from_db()
    for finished in (first, following):
        assert finished.status == Snapshot.StatusChoices.SEALED
        assert finished.downloaded_at is not None
    # The failed attempt is finished, so the next crawl run cannot pick it first again.
    assert broken.status == Snapshot.StatusChoices.SEALED
    assert broken.retry_at is None
    assert "FileExistsError" in broken.notes
    assert broken_output_dir.is_file()
    assert broken_output_dir.read_text() == "not a directory\n"
    assert not broken.archiveresult_set.filter(status="started").exists()
    assert crawl.status == Crawl.StatusChoices.SEALED


@pytest.mark.django_db(transaction=True)
def test_crawl_setup_failure_preserves_unattempted_snapshots(tmp_path):
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.crawls.models import Crawl
    from archivebox.core.models import Snapshot
    from archivebox.workers.runner import CrawlRunner

    crawl = Crawl.objects.create(
        urls="https://example.com/first\nhttps://example.com/second",
        config={"ABXPKG_LIB_DIR": str(tmp_path / "lib"), "PLUGINS": "base", "CHROME_BINARY": ""},
        created_by_id=get_or_create_system_user_pk(),
    )
    snapshots = [Snapshot.objects.create(crawl=crawl, url=url, depth=0) for url in crawl.get_urls_list()]
    # An unusable crawl root prevents setup before any snapshot attempt exists.
    # A snapshot-local storage failure instead belongs to that attempt and must
    # finish as a failure through abx-dl's normal lifecycle.
    output_dir = Path(crawl.output_dir)
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    output_dir.write_text("not a directory\n")

    with pytest.raises(FileExistsError):
        asyncio.run(CrawlRunner(crawl, show_progress=False).run())

    for snapshot in snapshots:
        snapshot.refresh_from_db()
        assert snapshot.status == Snapshot.StatusChoices.QUEUED
        assert snapshot.retry_at is not None
        assert snapshot.downloaded_at is None
        assert not snapshot.archiveresult_set.exists()
    assert output_dir.read_text() == "not a directory\n"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("algorithm", ["urls-one-by-one", "urls-all-at-once"])
def test_crawl_runner_installs_plugins_in_crawl_setup(client, api_headers, recursive_test_site, cached_abxpkg_lib_dir, algorithm):
    from abx_dl.events import CrawlEvent, InstallEvent
    from abxpkg.binary_service import BinaryRequestEvent
    from archivebox.crawls.models import Crawl
    from archivebox.workers.runner import CrawlRunner

    response = client.post(
        "/api/v1/crawls/crawls",
        data={
            "urls": [recursive_test_site["root_url"]],
            "config": {
                "PLUGINS": "chrome,wget,screenshot",
                "CRAWL_ALGORITHM": algorithm,
                "ABXPKG_LIB_DIR": str(cached_abxpkg_lib_dir),
                "CHROME_HEADLESS": True,
                "CHROME_SANDBOX": False,
                "CHROME_ISOLATION": "crawl",
            },
        },
        content_type="application/json",
        **api_headers,
    )
    assert response.status_code == 200, response.content
    crawl = Crawl.objects.get(pk=response.json()["id"])
    runner = CrawlRunner(crawl, show_progress=False)
    requests = []
    runner.bus.on(BinaryRequestEvent, lambda event: requests.append(event))
    events = []
    for event_type in (CrawlEvent, CrawlSetupEvent, InstallEvent, CrawlStartEvent):
        runner.bus.on(event_type, lambda event: events.append(event))

    asyncio.run(runner.run())

    # Both algorithms must finish one installation inside setup before
    # admitting snapshots. A separate installation can outlive its crawl.
    assert [type(event) for event in events] == [CrawlEvent, CrawlSetupEvent, InstallEvent, CrawlStartEvent]
    execution, setup, install, start = events
    assert setup.event_parent_id == start.event_parent_id == execution.event_id
    assert install.event_parent_id == setup.event_id
    assert requests
    assert all(request.event_parent_id == install.event_id and request.auto_install for request in requests)
    assert {"chrome", "wget"} <= {request.extra_context["plugin_name"] for request in requests}


@pytest.mark.django_db(transaction=True)
def test_crawl_runner_resolves_persona_and_crawl_config_for_each_live_snapshot():
    from abx_dl.events import SnapshotCompletedEvent
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.crawls.models import Crawl
    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.machine.models import Process
    from archivebox.personas.models import Persona
    from archivebox.workers.runner import CrawlRunner

    persona = Persona.objects.create(
        name="RuntimeConfig",
        config={
            "FAVICON_PROVIDER": "https://example.com/persona-first.ico",
            "FAVICON_TIMEOUT": 10,
        },
    )
    persona.ensure_dirs()
    crawl = Crawl.objects.create(
        urls="\n".join(
            [
                "https://www.python.org/",
                "https://www.djangoproject.com/",
                "https://www.wikipedia.org/",
            ],
        ),
        config={
            "PLUGINS": "favicon",
            "CRAWL_MAX_CONCURRENT_SNAPSHOTS": 1,
        },
        persona_id=persona.id,
        created_by_id=get_or_create_system_user_pk(),
    )
    runner = CrawlRunner(crawl)
    completed_snapshot_ids: list[str] = []

    async def update_config_between_snapshots(event: SnapshotCompletedEvent) -> None:
        if event.snapshot_id in completed_snapshot_ids:
            return
        completed_snapshot_ids.append(event.snapshot_id)
        if len(completed_snapshot_ids) == 1:
            persona.config = {
                **(persona.config or {}),
                "FAVICON_PROVIDER": "https://example.com/persona-second.ico",
            }
            await persona.asave(update_fields=["config"])
        elif len(completed_snapshot_ids) == 2:
            fresh_crawl = await Crawl.objects.aget(id=crawl.id)
            fresh_crawl.config = {
                **(fresh_crawl.config or {}),
                "FAVICON_PROVIDER": "https://example.com/crawl-third.ico",
            }
            await fresh_crawl.asave(update_fields=["config"])

    runner.bus.on(SnapshotCompletedEvent, update_config_between_snapshots)

    asyncio.run(runner.run())

    favicon_processes = [
        process
        for process in Process.objects.filter(process_type=Process.TypeChoices.HOOK).order_by("started_at")
        if process.cmd and "on_Snapshot__37_favicon.finite.bg.py" in str(process.cmd[0])
    ]
    providers = [process.env.get("FAVICON_PROVIDER") for process in favicon_processes]

    crawl.refresh_from_db()
    assert crawl.status == Crawl.StatusChoices.SEALED
    assert Snapshot.objects.filter(crawl=crawl, status=Snapshot.StatusChoices.SEALED).count() == 3
    assert (
        ArchiveResult.objects.filter(snapshot__crawl=crawl, plugin="favicon").exclude(status=ArchiveResult.StatusChoices.FAILED).count()
        == 3
    )
    assert providers == [
        "https://example.com/persona-first.ico",
        "https://example.com/persona-second.ico",
        "https://example.com/crawl-third.ico",
    ]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("warm_cache", [False, True])
def test_run_pending_crawls_processes_queued_crawl_and_real_binary(tmp_path, warm_cache):
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.crawls.models import Crawl
    from archivebox.core.models import Snapshot
    from archivebox.machine.models import Binary, Machine
    from archivebox.workers.runner import run_pending_crawls
    from django.utils import timezone

    if warm_cache:
        resolve_abxpkg_binary_env(tmp_path / "lib", "bash")

    crawl = Crawl.objects.create(
        urls="https://example.com",
        config={
            "ABXPKG_LIB_DIR": str(tmp_path / "lib"),
            "PLUGINS": "__archivebox_test_no_plugins__",
            "CHROME_BINARY": "",
        },
        status=Crawl.StatusChoices.QUEUED,
        retry_at=timezone.now(),
        created_by_id=get_or_create_system_user_pk(),
    )
    binary = Binary.objects.create(
        machine=Machine.current(),
        name="bash",
        status=Binary.StatusChoices.QUEUED,
        retry_at=timezone.now(),
        binproviders="env",
    )

    result = run_pending_crawls(daemon=False)

    crawl.refresh_from_db()
    binary.refresh_from_db()
    assert result == 0
    assert crawl.status == Crawl.StatusChoices.SEALED
    assert crawl.retry_at is None
    assert Snapshot.objects.filter(crawl=crawl, status=Snapshot.StatusChoices.SEALED).count() == 1
    assert binary.status == Binary.StatusChoices.INSTALLED, {
        "binaries": list(Binary.objects.filter(name="bash").values("id", "status", "retry_at", "abspath", "version", "sha256")[:5]),
        "processes": list(binary.process_set.values("status", "exit_code", "stdout", "stderr")[:5]),
    }
    assert binary.retry_at is None
    assert Path(binary.abspath).is_file()
    assert binary.version
    assert binary.binprovider == "env"


@pytest.mark.django_db(transaction=True)
def test_sealed_crawl_does_not_create_discovered_snapshots():
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.crawls.models import Crawl
    from archivebox.core.models import Snapshot

    crawl = Crawl.objects.create(
        urls="https://example.com",
        created_by_id=get_or_create_system_user_pk(),
        status=Crawl.StatusChoices.SEALED,
        retry_at=None,
        max_depth=3,
    )
    root = Snapshot.objects.create(
        url="https://example.com",
        crawl=crawl,
        status=Snapshot.StatusChoices.SEALED,
        retry_at=None,
    )

    assert crawl.create_snapshots_from_urls() == []
    assert crawl.create_discovered_snapshot(root, url="https://example.com/child", depth=1) is None
    assert crawl.snapshot_set.count() == 1


def test_wait_for_snapshot_tasks_surfaces_already_failed_task():
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.crawls.models import Crawl
    from archivebox.workers import runner as runner_module

    crawl = Crawl.objects.create(
        urls="https://example.com",
        created_by_id=get_or_create_system_user_pk(),
    )
    crawl_runner = runner_module.CrawlRunner(crawl)

    async def run_test():
        async def fail():
            raise RuntimeError("snapshot failed")

        task = asyncio.create_task(fail())
        await asyncio.sleep(0)
        crawl_runner.tasks["snap-1"] = task
        with pytest.raises(RuntimeError, match="snapshot failed"):
            await crawl_runner.wait_for_tasks()

    asyncio.run(run_test())


def test_wait_for_snapshot_tasks_returns_after_completed_tasks_are_pruned():
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.crawls.models import Crawl
    from archivebox.workers import runner as runner_module

    crawl = Crawl.objects.create(
        urls="https://example.com",
        created_by_id=get_or_create_system_user_pk(),
    )
    crawl_runner = runner_module.CrawlRunner(crawl)

    async def run_test():
        task = asyncio.create_task(asyncio.sleep(0))
        await task
        crawl_runner.tasks["snap-1"] = task
        await asyncio.wait_for(crawl_runner.wait_for_tasks(), timeout=0.5)
        assert crawl_runner.tasks == {}

    asyncio.run(run_test())


@pytest.mark.django_db(transaction=True)
def test_abx_process_service_background_process_finishes_after_process_exit(tmp_path, recursive_test_site, hermetic_lib_dir):
    from abx_dl.events import ProcessCompletedEvent, ProcessEvent
    from abx_dl.services.process_service import ProcessService
    from archivebox.machine.models import Process

    bus = create_bus(name="test_abx_process_service_background_process_finishes_after_process_exit")
    ProcessService(bus, emit_jsonl=False, interactive_tty=False)
    emitted_events = []

    async def collect_completed(event):
        emitted_events.append(event)

    bus.on(ProcessCompletedEvent, collect_completed)

    snap_dir = tmp_path / "snapshot"
    plugin_output_dir = snap_dir / "wget"
    plugin_output_dir.mkdir(parents=True)
    hook_path = Path(str(files("abx_plugins.plugins.wget").joinpath("on_Snapshot__35_wget.finite.bg.py")))
    wget_config = Path(str(files("abx_plugins.plugins.wget").joinpath("config.json")))
    install_real_binary("wget", binproviders="env,apt,brew")
    hook_env = resolve_abxpkg_binary_env(hermetic_lib_dir, deps_from=wget_config)

    async def run_test():
        try:
            event = ProcessEvent(
                plugin_name="wget",
                hook_name=hook_path.name,
                hook_path=str(hook_path),
                hook_args=[f"--url={recursive_test_site['root_url']}"],
                env={
                    **hook_env,
                    "WGET_ENABLED": "True",
                    "ABXPKG_LIB_DIR": str(hermetic_lib_dir),
                    "SNAP_DIR": str(snap_dir),
                },
                output_dir=str(plugin_output_dir),
                timeout=60,
                is_background=True,
                url=recursive_test_site["root_url"],
                process_type="hook",
                worker_type="hook",
            )
            await asyncio.wait_for(bus.emit(event).now(), timeout=0.5)
            completed = await bus.find(ProcessCompletedEvent, past=True, future=5.0)
            assert isinstance(completed, ProcessCompletedEvent)
            await completed.event_results_list()
            assert completed.status == "succeeded"
            records = [record for record in Process.parse_records_from_text(completed.stdout) if record.get("type") == "ArchiveResult"]
            saved = f"127.0.0.1+{recursive_test_site['base_url'].rsplit(':', 1)[-1]}/index.html"
            assert records == [
                {
                    "type": "ArchiveResult",
                    "status": "succeeded",
                    "output_str": f"wget/{saved}",
                    "output_json": {
                        "@context": "https://schema.org",
                        "@graph": [
                            {"@type": "MediaObject", "name": "html", "position": 2, "contentUrl": saved, "encodingFormat": "text/html"},
                        ],
                    },
                },
            ]
            assert completed.output_dir == str(plugin_output_dir)
            assert bus.event_is_child_of(completed, event)
        finally:
            await bus.destroy()

    asyncio.run(run_test())

    assert list(plugin_output_dir.rglob("index.html"))
    assert not list(plugin_output_dir.glob(f"{hook_path.name}.*.pid"))
    assert any(isinstance(event, ProcessCompletedEvent) for event in emitted_events)


@pytest.mark.django_db(transaction=True)
def test_run_pending_crawls_resolves_real_binary_through_abxpkg(tmp_path):
    from archivebox.machine.models import Binary, Machine
    from archivebox.workers import runner as runner_module

    binary = Binary.objects.create(
        machine=Machine.current(),
        name="bash",
        status=Binary.StatusChoices.QUEUED,
        retry_at=runner_module.timezone.now(),
        binproviders="env",
    )

    result = runner_module.run_pending_crawls(daemon=False)

    binary.refresh_from_db()
    assert result == 0
    assert binary.status == Binary.StatusChoices.INSTALLED
    assert binary.retry_at is None
    assert Path(binary.abspath).is_file()
    assert binary.version
    assert binary.binprovider == "env"


@pytest.mark.django_db(transaction=True)
def test_crawl_completed_event_requeues_active_snapshots():
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.crawls.models import Crawl
    from archivebox.core.models import Snapshot

    crawl = Crawl.objects.create(
        urls="https://ladybird.org/posts/windows-alpha/",
        created_by_id=get_or_create_system_user_pk(),
        status=Crawl.StatusChoices.STARTED,
        retry_at=None,
    )
    Snapshot.objects.create(
        url=crawl.urls,
        crawl=crawl,
        status=Snapshot.StatusChoices.STARTED,
        retry_at=None,
    )

    _emit_crawl_event(crawl, CrawlCompletedEvent)
    crawl.refresh_from_db()
    assert crawl.status == Crawl.StatusChoices.STARTED
    assert crawl.retry_at is not None


@pytest.mark.django_db(transaction=True)
def test_crawl_start_event_does_not_resurrect_cancelled_crawl():
    from django.utils import timezone

    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.crawls.models import Crawl

    now = timezone.now()
    crawl = Crawl.objects.create(
        urls="https://ladybird.org/posts/windows-alpha/",
        created_by_id=get_or_create_system_user_pk(),
        status=Crawl.StatusChoices.SEALED,
        retry_at=now,
    )

    _emit_crawl_event(crawl, CrawlStartEvent)
    crawl.refresh_from_db()
    assert crawl.status == Crawl.StatusChoices.SEALED
    assert crawl.retry_at == now


@pytest.mark.django_db(transaction=True)
def test_crawl_cleanup_event_requeues_unfinished_crawl():
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.crawls.models import Crawl
    from archivebox.core.models import Snapshot

    crawl = Crawl.objects.create(
        urls="https://ladybird.org/posts/windows-alpha/",
        created_by_id=get_or_create_system_user_pk(),
        status=Crawl.StatusChoices.STARTED,
        retry_at=None,
    )
    snapshot = Snapshot.objects.create(
        url=crawl.urls,
        crawl=crawl,
        status=Snapshot.StatusChoices.QUEUED,
        retry_at=None,
    )

    _emit_crawl_event(crawl, CrawlCleanupEvent, snapshot)
    crawl.refresh_from_db()
    assert crawl.status == Crawl.StatusChoices.STARTED
    assert crawl.retry_at is not None


@pytest.mark.django_db(transaction=True)
def test_crawl_completed_event_seals_finished_crawl():
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.crawls.models import Crawl
    from archivebox.core.models import Snapshot
    from django.utils import timezone

    crawl = Crawl.objects.create(
        urls="https://ladybird.org/posts/windows-alpha/",
        created_by_id=get_or_create_system_user_pk(),
        status=Crawl.StatusChoices.STARTED,
        retry_at=timezone.now(),
    )
    snapshot = Snapshot.objects.create(
        url=crawl.urls,
        crawl=crawl,
        status=Snapshot.StatusChoices.SEALED,
        retry_at=None,
    )

    _emit_crawl_event(crawl, CrawlCompletedEvent, snapshot)
    crawl.refresh_from_db()
    assert crawl.status == Crawl.StatusChoices.SEALED
    assert crawl.retry_at is None


@pytest.mark.django_db(transaction=True)
def test_snapshot_completed_event_bus_defers_finished_crawl_seal():
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.crawls.models import Crawl
    from archivebox.core.models import Snapshot
    from archivebox.services.snapshot_service import SnapshotService
    from archivebox.plugins.discovery import get_plugin_catalog
    from abx_dl.events import SnapshotCompletedEvent, SnapshotEvent
    from django.utils import timezone

    crawl = Crawl.objects.create(
        urls="https://chuck.is/usb-c/",
        created_by_id=get_or_create_system_user_pk(),
        status=Crawl.StatusChoices.STARTED,
        retry_at=timezone.now(),
    )
    snapshot = Snapshot.objects.create(
        url=crawl.urls,
        crawl=crawl,
        status=Snapshot.StatusChoices.STARTED,
        retry_at=None,
    )

    output_dir = str(snapshot.output_dir)

    async def emit_completed():
        bus = create_bus(name=f"test_snapshot_completed_{crawl.pk}")
        try:
            SnapshotService(bus, crawl_id=str(crawl.id), catalog=get_plugin_catalog())
            attempt = await run_event_now(bus.emit(SnapshotEvent(url=snapshot.url, snapshot_id=str(snapshot.id), output_dir=output_dir)))
            completed = SnapshotCompletedEvent(
                url=snapshot.url,
                snapshot_id=str(snapshot.id),
                output_dir=output_dir,
                event_parent_id=attempt.event_id,
            )
            await run_event_now(bus.emit(completed))
            await bus.wait_until_idle()
        finally:
            await bus.destroy()

    asyncio.run(emit_completed())
    snapshot.refresh_from_db()
    crawl.refresh_from_db()
    assert snapshot.status == Snapshot.StatusChoices.SEALED
    assert crawl.status == Crawl.StatusChoices.STARTED
    assert crawl.retry_at is not None


@pytest.mark.django_db(transaction=True)
def test_crawl_pause_keeps_hook_cleanup_owned_until_resume(crawl):
    from datetime import timedelta

    from abx_dl.events import SnapshotEvent
    from django.utils import timezone
    from django_abx_model_workers.events import TaskStopEvent

    from archivebox.core.models import Snapshot
    from archivebox.workers.models import RETRY_AT_MAX
    from archivebox.workers.runner import CrawlRunner

    snapshot = Snapshot.objects.create(crawl=crawl, url="https://thelastshelf.org/", status="started", retry_at=timezone.now())
    runner = CrawlRunner(crawl)
    key = str(snapshot.id)

    async def heartbeat():
        try:
            await run_event_now(runner.bus.emit(SnapshotEvent(url=snapshot.url, snapshot_id=key, output_dir=str(snapshot.output_dir))))
            until = timezone.now() + timedelta(minutes=2)
            assert await runner.renew_task(key, until) is True
            assert await sync_to_async(crawl.pause)()
            # Replacing the child's deadline is part of pausing the entire
            # crawl. Cancelling the task here would detach its live recorders.
            assert await runner.renew_task(key, until) is None
            await snapshot.arefresh_from_db()
            assert snapshot.is_paused and snapshot.retry_at == RETRY_AT_MAX
            assert await sync_to_async(crawl.resume)()
            assert await runner.renew_task(key, until) is False
            stops = await runner.bus.filter(TaskStopEvent, task_id=key, past=True, future=False)
            assert [stop.reason for stop in stops] == ["pause"]
            # A new owner may already have claimed the resumed work. That is
            # a real lease mismatch and must not trigger another pause.
            await snapshot.arefresh_from_db()
            assert await sync_to_async(snapshot.start_processing)()
            assert await runner.renew_task(key, until) is False
            assert await runner.bus.filter(TaskStopEvent, task_id=key, past=True, future=False) == stops
        finally:
            await runner.bus.destroy()

    asyncio.run(heartbeat())


@pytest.mark.django_db(transaction=True)
def test_delayed_snapshot_completion_cannot_seal_new_run():
    from datetime import timedelta

    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.crawls.models import Crawl
    from archivebox.core.models import Snapshot
    from archivebox.services.snapshot_service import SnapshotService
    from archivebox.plugins.discovery import get_plugin_catalog
    from abx_dl.events import SnapshotCompletedEvent, SnapshotEvent
    from django.utils import timezone

    crawl = Crawl.objects.create(urls="https://chuck.is/usb-c/", created_by_id=get_or_create_system_user_pk())
    old_retry_at = timezone.now() + timedelta(minutes=5)
    new_retry_at = old_retry_at + timedelta(minutes=5)
    snapshot = Snapshot.objects.create(
        url=crawl.urls,
        crawl=crawl,
        status=Snapshot.StatusChoices.STARTED,
        retry_at=old_retry_at,
    )

    output_dir = str(snapshot.output_dir)

    async def emit_runs():
        bus = create_bus(name=f"test_delayed_snapshot_completion_{crawl.pk}")
        try:
            SnapshotService(bus, crawl_id=str(crawl.id), catalog=get_plugin_catalog())
            old_event = await run_event_now(bus.emit(SnapshotEvent(url=snapshot.url, snapshot_id=str(snapshot.id), output_dir=output_dir)))
            assert await Snapshot.objects.filter(pk=snapshot.pk).aupdate(retry_at=new_retry_at) == 1
            new_event = await run_event_now(bus.emit(SnapshotEvent(url=snapshot.url, snapshot_id=str(snapshot.id), output_dir=output_dir)))
            assert old_event.event_id != new_event.event_id
            # The delayed completion belongs to the first attempt even though
            # both attempts share a snapshot ID and output directory.
            completed = SnapshotCompletedEvent(
                url=snapshot.url,
                snapshot_id=str(snapshot.id),
                output_dir=output_dir,
                event_parent_id=old_event.event_id,
            )
            await run_event_now(bus.emit(completed))
            await bus.wait_until_idle()
        finally:
            await bus.destroy()

    asyncio.run(emit_runs())
    snapshot.refresh_from_db()
    assert snapshot.status == Snapshot.StatusChoices.STARTED
    assert snapshot.retry_at == new_retry_at


@pytest.mark.django_db(transaction=True)
def test_deferred_snapshot_releases_owned_lease(crawl):
    from datetime import timedelta

    import psutil
    from django.utils import timezone

    from archivebox.core.models import Snapshot
    from archivebox.workers.runner import run_due_snapshot
    from django_abx_model_workers.resource_admission import RESOURCE_RECHECK_SECONDS

    reserve = psutil.virtual_memory().total + psutil.swap_memory().total + 1
    crawl.status = crawl.StatusChoices.STARTED
    crawl.config = {**crawl.config, "PLUGINS": "wget", "MEMORY_MIN_FREE": reserve}
    crawl.retry_at = timezone.now()
    crawl.save()
    snapshot = Snapshot.objects.create(
        crawl=crawl,
        url="https://example.com/lease",
        status=Snapshot.StatusChoices.QUEUED,
        retry_at=timezone.now(),
    )
    other_lease = timezone.now() + timedelta(minutes=5)
    other = Snapshot.objects.create(
        crawl=crawl,
        url="https://example.com/other-owner",
        status=Snapshot.StatusChoices.STARTED,
        retry_at=other_lease,
    )
    before = timezone.now()
    assert run_due_snapshot(snapshot, lock_seconds=60, wait_for_resources=False)
    snapshot.refresh_from_db()
    assert snapshot.retry_at <= timezone.now() + timedelta(seconds=RESOURCE_RECHECK_SECONDS)
    assert snapshot.retry_at >= before
    assert not snapshot.archiveresult_set.exists()
    other.refresh_from_db()
    assert other.retry_at == other_lease
    assert other.status == Snapshot.StatusChoices.STARTED


@pytest.mark.parametrize("change", ["lease", "paused", "excluded", "no_claim"])
def test_resource_deferral_preserves_unowned_snapshot_lease(crawl, change):
    from archivebox.workers.runner import CrawlRunner
    from datetime import timedelta

    import psutil
    from django.utils import timezone

    from archivebox.core.models import Snapshot

    crawl.status = crawl.StatusChoices.STARTED
    crawl.save()
    lease = timezone.now() + timedelta(minutes=5)
    snapshot = Snapshot.objects.create(crawl=crawl, url="https://example.com/owner", status=Snapshot.StatusChoices.STARTED, retry_at=lease)
    claim = (str(snapshot.pk), snapshot.status, lease)
    if change == "lease":
        snapshot.retry_at = lease + timedelta(minutes=1)
    elif change == "paused":
        snapshot.status = Snapshot.StatusChoices.PAUSED
    snapshot.save()
    expected = (snapshot.status, snapshot.retry_at)
    # A due sibling keeps genuine admission relevant even when this row pauses.
    Snapshot.objects.create(crawl=crawl, url="https://example.com/due", status=Snapshot.StatusChoices.QUEUED, retry_at=timezone.now())
    reserve = psutil.virtual_memory().total + psutil.swap_memory().total + 1
    assert CrawlRunner(crawl, config_overrides={"MEMORY_MIN_FREE": reserve}).defer(
        claimed=None if change == "no_claim" else claim,
        excluded=[snapshot.pk] if change == "excluded" else (),
    )
    snapshot.refresh_from_db()
    assert (snapshot.status, snapshot.retry_at) == expected
