"""Follow new captures into the supervised Sonic index on this machine."""

import asyncio
import logging
import shutil
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)


def sonic_directory():
    from atomicwrites import atomic_write
    from contextlib import suppress
    from archivebox.config.constants import CONSTANTS

    base = CONSTANTS.DATA_DIR / "sonic"
    # Keep the existing index on upgrade. If a formerly single-node data
    # volume is now shared, only one named node can adopt that legacy store.
    owner = base / "store" / "machine_id"
    if (base / "store" / "kv").is_dir():
        if not owner.exists():
            with suppress(FileExistsError), atomic_write(owner, overwrite=False) as stream:
                stream.write(CONSTANTS.MACHINE_ID)
        if owner.read_text() == CONSTANTS.MACHINE_ID:
            return base
    return base / CONSTANTS.MACHINE_ID


class SonicIndex:
    def __init__(self, config):
        from archivebox.plugins.discovery import get_plugin_catalog
        from archivebox.search.backends import search_backend_command_env

        plugin = get_plugin_catalog()["search_backend_sonic"]
        self.hook = next(h for h in plugin.filter_hooks("Snapshot") if "index" in h.name)
        self.env = search_backend_command_env(config)

    def index(self, snapshot):
        with tempfile.TemporaryDirectory() as directory:
            scratch = Path(directory)
            root = index_inputs(snapshot, scratch)
            if root is None:
                return False
            asyncio.run(self.execute(snapshot, root, scratch))
            return True

    def follow(self, pk, machine):
        from archivebox.core.models import Snapshot
        from archivebox.machine.models import Process
        from archivebox.storage.workers import with_snapshot_paths

        # downloaded_at is projected before the seal. Retain the ID during
        # publication, and forget deleted or superseded attempts.
        snapshot = Snapshot.objects.filter(pk=pk).only("status", "retry_at", "downloaded_at").first()
        if not snapshot or not snapshot.downloaded_at or snapshot.status == Snapshot.DELETING_STATE:
            return True
        if snapshot.status != "sealed" or snapshot.retry_at:
            return False
        # --index-only has an update parent. Only the normal capture hook
        # triggers replication, including when the writer's Sonic was down.
        captures = snapshot.archiveresult_set.filter(
            plugin=self.hook.plugin_name,
            status__in=["succeeded", "failed"],
            process__parent__process_type=Process.TypeChoices.ORCHESTRATOR,
        )
        if not captures.exclude(process__machine=machine, status="succeeded").exists():
            return True
        return self.index(with_snapshot_paths(Snapshot.objects).get(pk=pk))

    async def execute(self, snapshot, root, scratch):
        from abx_dl.execution import execute_hook
        from abx_dl.orchestrator import create_bus

        # Reuse the writer's extractor without installing the ArchiveBox projectors.
        # A replica must never publish a second ArchiveResult or reopen the crawl.
        bus = create_bus(name="SonicIndex")
        try:
            result = await execute_hook(
                self.hook,
                output_dir=scratch / self.hook.plugin_name,
                env={**self.env, "SNAP_DIR": str(root)},
                arguments={"url": snapshot.url, "snapshot_id": snapshot.pk.hex},
                bus=bus,
            )
            if result.exit_code != 0:
                raise RuntimeError(f"Sonic hook exited {result.exit_code}: {result.stderr[-500:]}")
        finally:
            await bus.destroy(clear=True)


def index_inputs(snapshot, scratch):
    from django.conf import settings
    from archivebox.config.constants import CONSTANTS
    from archivebox.storage.backends import archive_storage, valid_name
    from archivebox.storage.workers import active_upload

    root = snapshot.output_dir
    if "archive_remote" not in settings.STORAGES:
        return root if root.is_dir() else None

    # Preview uploads can expose just the favicon or screenshot. Never
    # acknowledge a URL-only posting while the body is still publishing.
    storage = archive_storage()
    prefix = root.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    files = dict(storage.children(prefix))
    if not files and not settings.ARCHIVE_STORAGE_UPLOAD and root.is_dir():
        return root
    if "index.jsonl" not in files or active_upload(f"core.snapshot:{snapshot.pk}"):
        return None
    # Read only possible extractor inputs from the SQL inventory. Keep them
    # outside the archive so the uploader cannot mistake them for new outputs.
    for name, size in files.items():
        if not valid_name(name) or size == 0:
            continue
        if name != "index.jsonl" and not name.lower().endswith(("/downloads.json", ".html", ".htm", ".txt", ".md")):
            continue
        target = scratch / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with storage.open(f"{prefix}/{name}") as source, target.open("wb") as output:
            shutil.copyfileobj(source, output)
    return scratch


def run():
    from abx_plugins.plugins.search_backend_sonic.daemon import is_port_listening
    from django.db import close_old_connections
    from django.utils import timezone

    from archivebox.config.common import get_config
    from archivebox.core.models import Snapshot
    from archivebox.machine.models import Machine
    from archivebox.storage.workers import read_checkpoint, save_checkpoint

    config = get_config()
    machine = Machine.current()
    index = SonicIndex(config)
    directory = Path(config.SONIC_DIR)
    path = directory / "store" / "checkpoint.json"
    state = read_checkpoint(path)
    # The supervisor prepares config.cfg before launching the runner. Cover
    # captures completed while Django was starting on our very first launch.
    since = datetime.fromisoformat(state["since"]) if state else datetime.fromtimestamp((directory / "config.cfg").stat().st_mtime, tz=UTC)
    seen = state.get("seen", {})
    pending = set(state.get("pending", []))
    while True:
        try:
            close_old_connections()
            # downloaded_at is indexed and advances on capture, never on a
            # metadata edit or --index-only. Overlap concurrent short commits
            # and remember unfinished publications independently of the cursor.
            until = timezone.now()
            recent = Snapshot.objects.filter(downloaded_at__gte=since, downloaded_at__lt=until).order_by()
            stamps = {pk.hex: ts.isoformat() for pk, ts in recent.values_list("pk", "downloaded_at")}
            pending.update(pk for pk, stamp in stamps.items() if seen.get(pk) != stamp)
            if pending and is_port_listening(config.SEARCH_BACKEND_SONIC_HOST_NAME, config.SEARCH_BACKEND_SONIC_PORT):
                for pk in sorted(pending):
                    try:
                        if index.follow(pk, machine):
                            pending.remove(pk)
                    except Exception:
                        logger.exception("Could not index snapshot %s in local Sonic", pk)
            cutoff = max(since, until - timedelta(minutes=1))
            seen = {pk: stamp for pk, stamp in stamps.items() if stamp >= cutoff.isoformat()}
            if not state or seen != state.get("seen") or pending != set(state.get("pending", [])):
                updated = {"since": cutoff.isoformat(), "seen": seen, "pending": sorted(pending)}
                save_checkpoint(path, updated)
                state = updated
            since = cutoff
        except Exception:
            logger.exception("Unable to synchronize Sonic")
        time.sleep(2)


if __name__ == "__main__":
    from archivebox.config.django import setup_django

    setup_django(check_db=True)
    run()
