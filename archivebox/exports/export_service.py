"""Snapshot export jobs use the existing Process lifecycle and logs."""

import fcntl
import hashlib
import json
import sys
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

from archivebox.config import CONSTANTS
from archivebox.machine.models import Machine, Process
from archivebox.misc.logging_util import read_process_log_tail
from django.utils import timezone

from .export_formats import ARCHIVE_FILES, ARCHIVE_FORMATS
from .queryset import normalize_export_query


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
            from archivebox.services.process_service import ProcessService

            ProcessService.launch(queued)


def export_log_prefix(*, query, user=None, public_only=False):
    query = normalize_export_query(query)
    principal = str(user.pk) if user is not None and user.is_authenticated else None
    selection = [sorted(query.lists()), principal, bool(public_only)]
    key = hashlib.sha256(json.dumps(selection, separators=(",", ":")).encode()).hexdigest()
    return str(CONSTANTS.DATA_DIR / "logs" / "site-exports" / key) + "/"


def export_directory(directory, format):
    from django.core.exceptions import SuspiciousFileOperation
    from django.utils._os import safe_join

    if format not in ARCHIVE_FORMATS:
        raise ValueError("Select an export format.")
    if not Path(directory).is_absolute():
        raise ValueError("Enter an absolute server directory path.")
    # A web request can choose a subdirectory, never a different server path.
    # Check both the submitted path and the actual target of any symlinks.
    root = CONSTANTS.DATA_DIR / "exports"
    try:
        parent = Path(safe_join(root, directory)).resolve()
    except SuspiciousFileOperation:
        raise ValueError("Select a directory inside exports.") from None
    if not parent.is_relative_to(root.resolve()):
        raise ValueError("Select a directory inside exports.")
    return parent


def export_question(format):
    return "Export as WACZ?" if format == "wacz" else "Export as Static HTML?"


def review_cli_export(queryset, format, user):
    import click

    from archivebox.core.share_review import approved_captures, capture_share

    # Group only the rows selected by --limit, retaining the requested order.
    if queryset.query.is_sliced:
        limited = queryset.values("pk")
        queryset = queryset.all()
        queryset.query.clear_limits()
        queryset = queryset.filter(pk__in=limited)
    question = export_question(format)
    scope, review = capture_share(None, queryset, question, user=user)
    if review:
        click.echo(review, err=True)
        if not click.confirm(question, err=True):
            raise ValueError("Export cancelled.")
    return approved_captures(queryset, scope)


def export_signer(prefix, format, directory):
    from django.core.signing import Signer

    # The prefix already binds the selection, account and public-only flag.
    # A review for a local download cannot authorize another output or path.
    return Signer(salt=json.dumps([prefix, format, str(directory)]))


def export_approval(process):
    args = process.cmd
    directory = Path(args[args.index("--destination") + 1]).parent
    logs = Path(process.pwd)
    signer = export_signer(str(logs.parent) + "/", args[args.index("--format") + 1], directory)
    approval = (logs / "approval").read_text()
    return approval, signer.unsign_object(approval)


def launch_export(
    *,
    query,
    user=None,
    public_only=False,
    directory,
    format,
    max_bytes=None,
    previous=None,
    parts=False,
    approval="",
):
    from archivebox.config.common import normalize_runtime_config
    from archivebox.plugins.discovery import get_subprocess_env, plugin_operation
    from django.conf import settings

    query = normalize_export_query(query)
    parent = export_directory(directory, format)
    process = Process(
        machine=Machine.current(),
        parent=previous or Process.current(),
        process_type=Process.TypeChoices.CLI,
        worker_type="site-export",
        timeout=CONSTANTS.MAX_HOOK_RUNTIME_SECONDS,
    )
    destination = parent / f"site-{process.pk}"
    logs = Path(export_log_prefix(query=query, user=user, public_only=public_only)) / str(process.pk)
    # Keep the reviewed domains out of command lines and downloadable files.
    # Persist before enqueueing so even an immediate worker sees the grant.
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "approval").write_text(approval)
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


def export_jobs(*, query, user=None, public_only=False, process_id=None):
    # Polling also advances the queue after an exporter was killed or crashed.
    launch_next_export()
    prefix = export_log_prefix(query=query, user=user, public_only=public_only)
    selected = Process.objects.filter(worker_type="site-export", pwd__startswith=prefix).defer("stdout", "stderr").order_by("-created_at")
    jobs = list(selected.filter(pk=process_id) if process_id is not None else selected[:10])
    return _read_reports(jobs)


def export_file(process) -> Path | None:
    args = process.cmd
    filename = ARCHIVE_FILES.get(args[args.index("--format") + 1])
    if not filename:
        return None
    # The worker started with an absolute, resolved parent and a fresh directory.
    # A link replacing either the directory or its file must never redirect a
    # previous download to a different job.
    destination = Path(args[args.index("--destination") + 1])
    file = destination / filename
    if destination.name != f"site-{process.pk}" or file.resolve() != file:
        return None
    return file if file.is_file() else None


def recent_export_jobs(user):
    from django.db.models import Q

    # History spans filters. Only read logs for this account's downloads,
    # and keep long-running jobs visible regardless of their start time.
    now = timezone.now()
    recent = (
        Process.objects.filter(process_type=Process.TypeChoices.CLI, worker_type="site-export")
        .filter(
            Q(status__in=[Process.StatusChoices.QUEUED, Process.StatusChoices.RUNNING])
            | Q(ended_at__gte=now - timedelta(hours=6), exit_code=0),
        )
        .exclude(delete_at__lte=now)
        .defer("stdout", "stderr")
        .order_by("-created_at")
    )
    jobs = []
    for process in recent.iterator():
        args = process.cmd
        if "--parts" not in args or "--user" not in args or args[args.index("--user") + 1] != str(user.pk):
            continue
        if args[args.index("--format") + 1] not in ARCHIVE_FILES:
            continue
        if process.status == Process.StatusChoices.EXITED and export_file(process) is None:
            continue
        jobs.append(process)
    return _read_reports(jobs)


def _read_reports(jobs):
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
    return jobs
