"""Site export jobs use the existing Process lifecycle and logs."""

import json
import hashlib
import sys
import fcntl
from contextlib import contextmanager
from pathlib import Path

from archivebox.config import CONSTANTS
from archivebox.machine.models import Machine, Process
from archivebox.misc.logging_util import read_process_log_tail
from django.utils import timezone
from .scope import crawl_site_scope, site_snapshot_filters

FORMATS = {"html_zip": "Static HTML ZIP", "html": "Static HTML to Disk", "wacz": "WACZ"}


@contextmanager
def export_lock(*, blocking=True):
    # One local lock covers scheduling and the entire writer. The kernel releases
    # it on cancellation/crash; never unlink it, which would create a second lock.
    path = CONSTANTS.DEFAULT_TMP_DIR / "site-export.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        yield True


def launch_next_export():
    with export_lock(blocking=False) as acquired:
        if not acquired:
            return
        jobs = Process.objects.filter(machine=Machine.current(), worker_type="site-export").defer("stdout", "stderr")
        # A launched child may still be importing Django before it acquires the
        # same lock. Its existing Process row closes that startup race.
        for running in jobs.filter(status=Process.StatusChoices.RUNNING):
            running.poll()
            if running.status == Process.StatusChoices.RUNNING:
                return
        if queued := jobs.filter(status=Process.StatusChoices.QUEUED).order_by("created_at", "id").first():
            try:
                queued.launch(background=True, cwd=str(CONSTANTS.DATA_DIR))
            except OSError:
                Process.objects.filter(pk=queued.pk).update(status=Process.StatusChoices.EXITED, exit_code=1, ended_at=timezone.now())
                raise


def export_log_prefix(scope=None, *, query=None, user=None, public_only=False):
    from archivebox.core.exports import normalize_export_query

    query = normalize_export_query(query if query is not None else site_snapshot_filters(scope or ""))
    principal = str(user.pk) if user is not None and user.is_authenticated else None
    selection = [sorted(query.lists()), principal, bool(public_only)]
    key = hashlib.sha256(json.dumps(selection, separators=(",", ":")).encode()).hexdigest()
    return str(CONSTANTS.DATA_DIR / "logs" / "site-exports" / key) + "/"


def launch_export(
    crawl=None,
    *,
    scope=None,
    query=None,
    user=None,
    public_only=False,
    directory,
    format,
    max_bytes=None,
    previous=None,
    parts=False,
):
    from django.conf import settings
    from archivebox.config.common import normalize_runtime_config
    from archivebox.core.exports import MAX_ARCHIVE_BYTES, normalize_export_query
    from archivebox.plugins.discovery import get_subprocess_env, plugin_operation

    if query is not None and (scope or crawl is not None):
        raise ValueError("Select a snapshot query or a domain scope, not both.")
    query = normalize_export_query(query if query is not None else site_snapshot_filters(scope or crawl_site_scope(crawl)))
    if format not in FORMATS:
        raise ValueError("Select an export format.")
    format = next(value for value in FORMATS if value == format)
    if format in {"html_zip", "wacz"}:
        max_bytes = min(max_bytes, MAX_ARCHIVE_BYTES) if max_bytes and max_bytes > 0 else MAX_ARCHIVE_BYTES
    parent = Path(directory)
    if not parent.is_absolute():
        raise ValueError("Enter an absolute server directory path.")
    parent = parent.resolve()
    process = Process(
        machine=Machine.current(),
        parent=previous or Process.current(),
        process_type=Process.TypeChoices.CLI,
        worker_type="site-export",
        timeout=CONSTANTS.MAX_HOOK_RUNTIME_SECONDS,
    )
    destination = parent / f"site-{process.pk}"
    logs = Path(export_log_prefix(query=query, user=user, public_only=public_only)) / str(process.pk)
    process.pwd = str(logs)
    process.cmd = [
        sys.executable,
        "-m",
        "archivebox",
        "manage",
        "site_export",
        "--query",
        query.urlencode(),
        "--before",
        previous.cmd[previous.cmd.index("--before") + 1] if previous else timezone.now().isoformat(),
        "--format",
        format,
        "--destination",
        str(destination),
        "--process-id",
        str(process.pk),
    ]
    if parts:
        process.cmd.append("--parts")
    if previous:
        process.cmd.extend(["--previous", str(previous.pk)])
    if user is not None and user.is_authenticated:
        process.cmd.extend(["--user", str(user.pk)])
    if public_only:
        process.cmd.append("--public-only")
    if max_bytes is not None:
        process.cmd.extend(["--max-bytes", str(int(max_bytes))])
    config = normalize_runtime_config(settings.CONFIG)
    attributes = {
        "process.id": str(process.pk),
        "process.parent_id": str(process.parent_id),
        "process.type": process.process_type,
        "worker.type": process.worker_type,
    }
    if user is not None and user.is_authenticated:
        attributes.update({"user.id": str(user.pk), "user.name": user.get_username()})
        if getattr(user, "email", None):
            attributes["user.email"] = user.email
    # The child outlives this request. Capture the active operation before Popen
    # so SQL, progress logs and failures continue the requesting trace.
    with plugin_operation("site_export.launch", config, attributes=attributes):
        process.env.update(get_subprocess_env(config))
        process.save()
        launch_next_export()
        process.refresh_from_db()
        return process


def export_jobs(crawl=None, *, scope=None, query=None, user=None, public_only=False, process_id=None):
    # Polling also advances the queue after an exporter was killed or crashed.
    launch_next_export()
    query = query if query is not None else site_snapshot_filters(scope or crawl_site_scope(crawl))
    prefix = export_log_prefix(query=query, user=user, public_only=public_only)
    selected = Process.objects.filter(worker_type="site-export", pwd__startswith=prefix).defer("stdout", "stderr").order_by("-created_at")
    jobs = list(selected.filter(pk=process_id) if process_id is not None else selected[:10])
    for process in jobs:
        if process.status != Process.StatusChoices.QUEUED:
            process.poll()
        process.export_report = {}
        path = process.stdout_file
        if path:
            # Only the latest complete progress record is needed.
            for line in reversed(read_process_log_tail(path).splitlines()):
                try:
                    entry = json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    continue
                if isinstance(entry, dict) and "destination" in entry:
                    process.export_report = entry
                    break
        if not process.export_report and "--destination" in process.cmd:
            process.export_report = {"destination": process.cmd[process.cmd.index("--destination") + 1]}
        format = process.cmd[process.cmd.index("--format") + 1]
        process.export_label = FORMATS.get(format, format)
    return jobs
