"""Plugin jobs for archivebox update and supervised collection services."""

import asyncio
import json
import logging
import re
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from itertools import islice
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


def snapshot_inputs(snapshot, scratch, accepts):
    from django.conf import settings
    from archivebox.config.constants import CONSTANTS
    from archivebox.storage.backends import DOWNLOAD_WORKERS, archive_storage, valid_name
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
    upload = f"core.snapshot:{snapshot.pk}"
    if "index.jsonl" not in files and not active_upload(upload):
        from archivebox.storage.maintenance import remote_files

        # Older inventories built from hook outputs omit the root manifest
        # and sometimes article files too. List only this capture, without
        # repairing the catalog or treating a preview as a complete upload.
        links = set()
        base = prefix + "/"
        published = {key.removeprefix(base): size for key, size in remote_files(storage.remote, base, links=links)}
        published.update((name, size) for name, size in files.items() if base + name in links and name not in published)
        files = published
    if "index.jsonl" not in files or active_upload(upload):
        raise FileNotFoundError(f"Snapshot not published: {snapshot.pk}")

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
    # within the same budget as replay and finish all reads before cleanup.
    names = (name for name, size in files.items() if size and valid_name(name) and accepts(name))
    with ThreadPoolExecutor(max_workers=DOWNLOAD_WORKERS) as pool:
        list(pool.map(stage, names))
    return scratch


async def execute(snapshot, job, plugin, env, root, output):
    from abx_dl.execution import execute_hook
    from abx_dl.orchestrator import create_bus
    from archivebox.plugins.discovery import get_plugin_catalog

    hook = next(h for h in get_plugin_catalog()[plugin].filter_hooks("Snapshot") if h.path.name == job["hook"])
    # A new bus runs the standalone hook without capture event projectors.
    # No crawl lease, process projection, or writes to the archived output.
    bus = create_bus(name="Update")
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


def run_jobs(snapshots, flags=None, *, batch_size=500, command=None, wait_for_turn=None, follow=None):
    from django.db import close_old_connections
    from archivebox.config.common import get_config
    from archivebox.config.constants import CONSTANTS
    from archivebox.core.models import Snapshot
    from archivebox.core.takeover_util import command_owns_foreground_runner, foreground_update, runtime_stack_starting
    from archivebox.plugins.discovery import get_enabled_plugins
    from archivebox.plugins.services import ensure_plugin_services
    from archivebox.plugins.host import plugin_command_env
    from archivebox.storage.workers import settled, with_snapshot_paths

    config = get_config()
    env = {**plugin_command_env(config), "DATA_DIR": str(CONSTANTS.DATA_DIR)}
    enabled = get_enabled_plugins(config=config)
    failed = completed = 0
    eligible = settled(Snapshot) if follow else Snapshot.objects.filter(status=Snapshot.StatusChoices.SEALED)

    def recent(*, since=None, before=None, limit=None):
        close_old_connections()
        rows = eligible.filter(downloaded_at__isnull=False)
        if since:
            rows = rows.filter(downloaded_at__gte=since)
        if before:
            rows = rows.filter(pk__lt=before)
        return [pk.hex for pk in rows.order_by("-pk").values_list("pk", flat=True)[:limit]]

    def run(flag, plugin, job):
        service = job.get("service") and not follow

        def owns():
            return command is None or (
                command_owns_foreground_runner(command, data_dir=CONSTANTS.DATA_DIR)
                and not runtime_stack_starting(data_dir=CONSTANTS.DATA_DIR)
            )

        def ready():
            if wait_for_turn:
                wait_for_turn(services=bool(service))
            if service:
                ensure_plugin_services(config, plugin_names={plugin}, reason="update", keep_running=owns)

        def batches():
            rows = snapshots.filter(status=Snapshot.StatusChoices.SEALED).select_related(None).prefetch_related(None).only("id")
            stream = rows.paged_iterator(chunk_size=batch_size)
            while page := list(islice(stream, batch_size)):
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
                with foreground_update(command):
                    if owns():
                        yield
                        return
                ready()

        def process(pk):
            nonlocal failed, completed
            try:
                with admission():
                    snapshot = with_snapshot_paths(eligible).filter(pk=pk).first()
                    if snapshot is None:
                        return False
                    # Storage can resolve remote files and deferred metadata
                    # through synchronous ORM calls. Finish staging before asyncio.
                    with tempfile.TemporaryDirectory() as directory:
                        scratch = Path(directory)
                        root = snapshot_inputs(snapshot, scratch, job["inputs"])
                        asyncio.run(execute(snapshot, job, plugin, env, root, scratch / plugin))
                completed += 1
                return True
            except Exception as error:
                failed += 1
                logging.error("%s failed for %s: %s", plugin, pk, error)
                return False

        if follow:
            job["follow"](env, recent, process)
        else:
            print(f"[*] Running {flag} for {plugin}", flush=True)
            ready()
            job["run"](env, batches(), process)

    for flag, plugins in get_update_jobs().items():
        for plugin, job in plugins.items():
            if plugin not in enabled or (follow and follow != plugin):
                continue
            if (flags is None and job.get("scheduled")) or (flags and flag in flags):
                run(flag, plugin, job)
    if not follow:
        print(f"Completed update jobs: {completed}\nFailed update jobs: {failed}")
    return failed


if __name__ == "__main__":
    from archivebox.config.django import setup_django

    setup_django(check_db=True)
    run_jobs(None, [sys.argv[2]], follow=sys.argv[1])
