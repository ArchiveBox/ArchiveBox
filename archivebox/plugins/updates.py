"""Plugin jobs for archivebox update and supervised collection services."""

import asyncio
import json
import logging
import re
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from contextvars import copy_context
from itertools import batched, islice
from pathlib import Path


def get_update_jobs():
    from archivebox.plugins.discovery import get_plugin_apps
    from archivebox.plugins.host import host

    jobs = {}
    for plugin, app in get_plugin_apps().items():
        getter = getattr(app, "get_update_jobs", None)
        for job in getter(host) if getter else ():
            flag = job["flag"]
            if not re.fullmatch(r"--[a-z][a-z0-9-]*", flag) or not callable(job["run"]):
                raise ValueError(f"Invalid update job in {plugin}")
            group = jobs.setdefault(flag, {})
            if plugin in group or any(other["help"] != job["help"] for other in group.values()):
                raise ValueError(f"Conflicting update flag {flag} in {plugin}")
            group[plugin] = job
    return jobs


def scan_jobs(config):
    """Only local managed services and explicitly enabled plugins may catch up."""
    import os
    from archivebox.plugins.discovery import get_enabled_plugins

    from archivebox.workers.filesystem_background_jobs import filesystem_background_jobs

    managed = os.environ.get("ARCHIVEBOX_MANAGED_SERVICES", "").split()
    enabled = get_enabled_plugins(config=config)
    return {
        job["task"]: job
        for job in filesystem_background_jobs().values()
        if "task" in job and job["task"][0] in enabled and (not (service := job["plugin"].get("service")) or service in managed)
    }


def snapshot_inputs(snapshot, scratch, accepts):
    from django.conf import settings
    from archivebox.config.constants import CONSTANTS
    from django_filesystem_migrations.storage import DOWNLOAD_WORKERS
    from archivebox.storage.backends import UploadPending, archive_storage, valid_name
    from archivebox.storage.workers import active_upload

    root = snapshot.output_dir

    def metadata():
        # A metadata-only bookmark has no capture directory. Supply the same
        # JSONL record as a capture without creating or publishing any files.
        (scratch / "index.jsonl").write_text(json.dumps(snapshot.to_json()) + "\n")
        return scratch

    if "archive_remote" not in settings.STORAGES:
        if root.is_dir():
            return root
        if snapshot.downloaded_at is None:
            return metadata()
        raise FileNotFoundError(f"Missing snapshot directory: {root}")

    # Previews may arrive before the archived body. Wait for publication
    # rather than permanently indexing just the URL or a partial upload.
    storage = archive_storage()
    prefix = root.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    files = dict(storage.children(prefix))
    if not files:
        if not settings.ARCHIVE_STORAGE_UPLOAD and root.is_dir():
            return root
        if snapshot.downloaded_at is None and not root.is_dir():
            return metadata()
    if "index.jsonl" not in files or active_upload(f"core.snapshot:{snapshot.pk}", all_machines=True):
        raise UploadPending(f"Snapshot not published: {snapshot.pk}")

    def stage(name):
        from django.db import connections

        key = f"{prefix}/{name}"
        target = scratch / name
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            with target.open("wb") as output:
                output.writelines(storage.chunks(key))
        finally:
            # A miss may check the publisher's lease on this worker thread.
            connections.close_all()

    # Cold captures often have dozens of small files. Overlap their GETs
    # within the same budget as snapshot and finish all reads before cleanup.
    names = (name for name, size in files.items() if size and valid_name(name) and accepts(name))
    with ThreadPoolExecutor(max_workers=DOWNLOAD_WORKERS) as pool:
        # A storage miss can issue SQL too. Keep it under the same update as the snapshot.
        context = copy_context()
        list(pool.map(lambda name: context.copy().run(stage, name), names))
    return scratch


async def execute(snapshot, job, plugin, env, root, output):
    from abx_dl.execution import execute_hook
    from abx_dl.orchestrator import create_bus
    from archivebox.plugins.discovery import get_plugin_catalog

    hook = next(h for h in get_plugin_catalog()[plugin].filter_hooks("Snapshot") if h.path.name == job["hook"])
    # A new bus runs the standalone hook without capture event projectors.
    # No crawl lease, process projection, or writes to the archived output.
    bus = create_bus(name=f"Update_{snapshot.pk.hex}")
    try:
        result = await execute_hook(
            hook,
            output_dir=output,
            env={**env, "SNAP_DIR": str(root), "OUTPUT_DIR": str(output)},
            arguments={"url": snapshot.url, "snapshot_id": snapshot.pk.hex},
            bus=bus,
        )
        if result.exit_code != 0:
            raise RuntimeError(f"Hook exited {result.exit_code}: {result.stderr[-500:]}")
    finally:
        await bus.destroy(clear=True)


def process_snapshot(eligible, pk, job, plugin, env):

    # Recheck eligibility after the plugin's lookup. A deletion or rerun
    # can start while a remote service is answering the membership query.
    snapshot = eligible.with_snapshot_paths().filter(pk=pk).first()
    if snapshot is None:
        return False
    # Finish synchronous ORM and storage work before entering asyncio.
    with tempfile.TemporaryDirectory() as directory:
        scratch = Path(directory)
        root = snapshot_inputs(snapshot, scratch, job["inputs"])
        asyncio.run(execute(snapshot, job, plugin, env, root, scratch / plugin))
    return True


def process_snapshots(eligible, ids, job, plugin, env, *, admission=None, report=None, automatic=False):
    """Recheck a scanner page against the plugin before running missing hooks."""
    from django.db import connections
    from archivebox.storage.backends import UploadPending, close_thread_storage
    from archivebox.workers.resource_admission import resource_admission

    # Never let a plugin membership response expand the caller's selection.
    missing = set(job["scan"](env, ids))
    pending = [pk for pk in ids if pk in missing]
    if not pending:
        return 0, 0

    def run(pk):
        try:
            return process_snapshot(eligible, pk, job, plugin, env), 0
        except Exception as error:
            # The scanner revisits unpublished captures. An explicit request
            # instead reports which files it could not read.
            if (automatic or report) and isinstance(error, UploadPending):
                return False, 0
            logging.error("%s failed for %s: %s", plugin, pk, error)
            return False, 1
        finally:
            if workers > 1:
                close_thread_storage()
                connections.close_all()

    # Each hook is a subprocess and may also stage several remote files.
    # Keep one foreground ownership marker around a bounded group so another
    # command can take over between groups without interrupting live hooks.
    workers = min(8, len(pending), resource_admission.http_workers())
    completed = failed = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for group in batched(pending, workers):
            with admission() if admission else nullcontext():
                if report:
                    report(dict(done=completed, total=len(pending)))
                # Executor threads lose the command's trace, leaving eligibility
                # queries parentless. Concurrent tasks cannot enter one Context.
                context = copy_context()
                results = pool.map(lambda pk: context.copy().run(run, pk), group) if workers > 1 else map(run, group)
                for done, errors in results:
                    completed += int(done)
                    failed += errors
    return completed, failed


def run_jobs(snapshots, flags=None, *, batch_size=500, command=None, wait_for_turn=None, automatic=False):
    from archivebox.config.common import get_config
    from archivebox.config.constants import CONSTANTS
    from archivebox.core.models import Snapshot
    from archivebox.core.takeover_util import foreground_runner, FOREGROUND_UPDATE, runtime_stack_starting
    from django_supervisord_takeover.takeover_util import foreground_update
    from archivebox.plugins.discovery import get_enabled_plugins
    from archivebox.plugins.services import ensure_plugin_services
    from archivebox.plugins.host import plugin_command_env

    config = get_config()
    env = {**plugin_command_env(config), "DATA_DIR": str(CONSTANTS.DATA_DIR)}
    enabled = get_enabled_plugins(config=config)
    failed = completed = 0
    if automatic:
        from archivebox.core.rescan import scan_candidates

        tasks = scan_jobs(config)
        if not tasks:
            return 0
        eligible = scan_candidates().filter(fs_version=Snapshot.filesystem.current)
        snapshots = snapshots.filter(pk__in=eligible.values("pk"))
    else:
        tasks = None
        eligible = Snapshot.objects.filter(status=Snapshot.StatusChoices.SEALED)

    def run(flag, plugin, job):
        nonlocal completed, failed
        service = None if automatic else job.get("service")

        def owns():
            return command is None or (foreground_runner().owns(command) and not runtime_stack_starting())

        def ready():
            if wait_for_turn:
                wait_for_turn(services=bool(service))
            if service:
                ensure_plugin_services(config, plugin_names={plugin}, reason="update", keep_running=owns)

        def batches():
            rows = snapshots.filter(status=Snapshot.StatusChoices.SEALED).select_related(None).prefetch_related(None).only("id")
            from archivebox.core.rescan import SCAN_BUDGET

            # A membership scan that checks one ID per request must fit the
            # same deadline on a large update as it does in the scanner.
            size = min(batch_size, SCAN_BUDGET * job.get("scan_batch_size", batch_size))
            stream = rows.paged_iterator(chunk_size=size)
            while page := list(islice(stream, size)):
                if wait_for_turn and not owns():
                    ready()
                yield [row.pk.hex for row in page]

        @contextmanager
        def admission():
            if not service or command is None:
                if wait_for_turn:
                    wait_for_turn()
                yield
                return
            # Takeover checks the marker before restarting services. If the
            # owner changed before admission, yield without launching a hook.
            while True:
                with foreground_update(command, FOREGROUND_UPDATE):
                    if owns():
                        yield
                        return
                ready()

        def process(pk):
            nonlocal failed, completed
            try:
                with admission():
                    if not process_snapshot(eligible, pk, job, plugin, env):
                        return False
                completed += 1
                return True
            except Exception as error:
                failed += 1
                logging.error("%s failed for %s: %s", plugin, pk, error)
                return False

        label = job.get("label", job["help"]) if automatic else f"Running {flag} for {plugin}"
        print(f"[*] {label}", flush=True)
        ready()
        if callable(job.get("scan")):
            for ids in batches():
                done, errors = process_snapshots(eligible, ids, job, plugin, env, admission=admission, automatic=automatic)
                completed += done
                failed += errors
        else:
            job["run"](env, batches(), process)

    for flag, plugins in get_update_jobs().items():
        for plugin, job in plugins.items():
            if plugin not in enabled or (tasks is not None and (plugin, flag) not in tasks):
                continue
            if (flags is None and job.get("scheduled")) or (flags and flag in flags):
                try:
                    run(flag, plugin, job)
                except (ConnectionError, TimeoutError) as error:
                    # Membership checks contact the backend before processing
                    # a snapshot. Report that failure and let other jobs run.
                    failed += 1
                    logging.error("%s failed for %s: %s", flag, plugin, error)
    print(f"Completed update jobs: {completed}\nFailed update jobs: {failed}")
    return failed
