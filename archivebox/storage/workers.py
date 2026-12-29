"""Upload sealed outputs independently of the runner and HTTP processes."""

import argparse
import hashlib
import heapq
import json
import logging
import os
import stat
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed, wait
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from itertools import batched, chain
from pathlib import Path

from archivebox.storage import UPLOAD_BATCH_SIZE

SMALL_UPLOAD_BYTES = 256 * 1024

logger = logging.getLogger(__name__)


def storage_worker(*, previews=False, catalog=False):
    from archivebox.workers.supervisord_util import _shell_join, archivebox_worker_environment

    command = [sys.executable, "-m", "archivebox.storage.workers"]
    name = "worker_storage"
    if catalog:
        name += "_catalog"
        command.append("--catalog")
    if previews:
        name += "_previews"
        command.append("--previews")
    return {
        "name": name,
        "command": _shell_join(command),
        "environment": archivebox_worker_environment(command, PYTHONUNBUFFERED="1"),
        "autostart": "false",
        "autorestart": "true",
        "stopasgroup": "true",
        "killasgroup": "true",
        "stdout_logfile": f"logs/{name}.log",
        "redirect_stderr": "true",
    }


def fingerprint(info):
    # ctime catches same-size edits even when a subprocess restores mtime.
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def list_preview_files():
    from archivebox.plugins.discovery import get_plugin_default_output_path, get_screenshot_filenames, get_snapshot_role_names

    # Prioritize the exact same covers as the grid, including older aliases.
    files = {}
    for role in ("list_icon", "primary_preview"):
        for name in get_snapshot_role_names(role):
            default = get_plugin_default_output_path(name)
            files[name] = get_screenshot_filenames(name) or ((default.removeprefix(f"{name}/"),) if default else ())
    return files


def local_outputs(root, base, *, since=0, previews=False, known=None, directories=None, aliases=None):
    """Walk the capture itself. The upload pass MUST mirror its names.

    A hook's output_files describes its results for the UI. It intentionally
    omits logs, dotfiles and symlinks that a saved document can still use.
    Never filter a full upload by that manifest, preview priority, visibility,
    or whether a link opens locally. The original path is part of the capture.
    Only the separate metadata and early preview passes may select a subset.
    """
    from archivebox.plugins.output_groups import output_plugin_order, plugin_card_is_hidden
    from archivebox.storage.backends import valid_name

    from abx_dl.output_files import OUTPUT_FILE_METADATA_SUFFIXES

    # The shelf and tray may fetch the same document from different nodes.
    # Publish small card inputs alongside list covers, without walking the
    # page's response tree or making large documents hold up the next seal.
    preview_files = list_preview_files()
    priority: dict[str, tuple] = {name: (0,) for name in preview_files}
    remaining = UPLOAD_BATCH_SIZE - sum(map(len, preview_files.values()))
    if not root.resolve(strict=True).is_relative_to(base.resolve()):
        raise ValueError(f"Invalid capture directory: {root}")
    # Validate the shared prefix once. Building a Path and recomputing its
    # relative name for every response dominates a warm reconciliation.
    relative = root.relative_to(base)
    if relative.parts and not valid_name(relative.as_posix()):
        return
    pending = [(root, relative.as_posix() + "/" if relative.parts else "")]
    while pending:
        directory, prefix = pending.pop()
        plugin = os.path.basename(directory)
        if previews and directory != root and plugin not in preview_files and remaining <= 0:
            continue
        signature = None
        if directories is not None:
            # Several hooks can share a directory. A new child changes the
            # directory itself, but a nested addition leaves its ancestors
            # untouched. Revisit child directories even on a parent hit.
            info = os.lstat(directory)
            if not stat.S_ISDIR(info.st_mode):
                continue
            signature = fingerprint(info)
            cached = directories.get(directory)
            if cached and cached[0] == signature:
                pending.extend(reversed(cached[1]))
                continue
        dirs = []
        # Close the directory before yielding a batch to a slow remote PUT.
        # DirEntry keeps the native path for lstat without resolving symlinks.
        with os.scandir(directory) as entries:
            children = list(entries)
        for entry in children:
            if known is not None and (prefix + entry.name in known or entry.name == ".hooks"):
                continue
            if not valid_name(entry.name):
                continue
            if entry.is_dir(follow_symlinks=False):
                if directory == root and entry.name not in preview_files:
                    order = output_plugin_order(entry.name)
                    if order.group in {"article_text", "metadata"} and not plugin_card_is_hidden(entry.name):
                        priority[entry.name] = (1, *order.sort_key(0))
                if previews and (directory != root or entry.name not in priority):
                    continue
                dirs.append((entry.path, prefix + entry.name + "/"))
            elif aliases is not None and entry.is_symlink():
                # lstat/readlink also work after cache eviction. Following the
                # symlink would lose paths whose targets exist only remotely
                # and could walk outside this snapshot or into a directory loop.
                relative = entry.path[len(os.fspath(root)) + 1 :]
                aliases[relative] = (os.readlink(entry.path), fingerprint(os.lstat(entry.path)))
            elif entry.is_file(follow_symlinks=False) and (aliases is not None or not entry.name.startswith(".archivebox-")):
                if previews and (directory == root or (plugin in preview_files and entry.name not in preview_files[plugin])):
                    continue
                if known is not None and (entry.name.endswith(OUTPUT_FILE_METADATA_SUFFIXES) or entry.name == ".DS_Store"):
                    continue
                info = os.lstat(entry.path)
                if stat.S_ISREG(info.st_mode) and info.st_ctime_ns >= since:
                    if previews and plugin not in preview_files:
                        if remaining <= 0 or info.st_size > SMALL_UPLOAD_BYTES:
                            continue
                        remaining -= 1
                    yield prefix + entry.name, info
        if directory == root:
            # The list view requests these immediately after sealing. Send
            # them in the first batch, before large trees of response bodies
            # can leave both public nodes waiting on a single upload claim.
            dirs.sort(key=lambda item: priority.get(os.path.basename(item[0]), (2,)))
        if directories is not None:
            # Save the pre-listing signature so a concurrent create invalidates
            # the entry. The independent seal scan never uses this cache.
            directories[directory] = signature, dirs
        pending.extend(reversed(dirs))


def compare_remote(remote, name, expected):
    if hasattr(remote, "sha256"):
        digest = remote.sha256(name)
    else:
        with remote.open(name, "rb") as saved:
            digest = hashlib.file_digest(saved, "sha256").digest()
    if digest != bytes.fromhex(expected):
        raise FileExistsError(name)


def prepare_rerun(snapshot, *, overwrite=False):
    from archivebox.storage.backends import archive_storage

    # Only the machine preparing this rerun has this local marker. A stale
    # cache on another node cannot claim the new ArchiveResult as its own.
    marker = checkpoint_path(archive_storage(), snapshot).with_suffix(".rerun")
    save_checkpoint(marker, {"started": time.time(), "overwrite": overwrite})


def rerun_outputs(snapshot, started, prefix, *, overwrite=False):
    from archivebox.config.constants import CONSTANTS

    # A full overwrite clears downloaded_at and sets it again after all
    # writers finish. Match the sealed files even when navigation failed
    # and wrote an empty index, or Chrome changed a file after its tab hook.
    # A targeted extraction may replace only its successful hook outputs.
    finished = snapshot.downloaded_at.timestamp() if snapshot.downloaded_at else 0
    results = snapshot.archiveresult_set.filter(start_ts__isnull=False, end_ts__isnull=False).order_by("end_ts")
    results = results.filter(status__in=["succeeded", "failed", "noresults"] if overwrite else ["succeeded"])
    outputs = {}
    for result in results:
        if result.start_ts.timestamp() < started:
            continue
        manifest = result.output_file_map()
        for key, metadata in manifest.items():
            name = result.output_file_path(key, manifest)
            if name and not metadata.get("is_dir"):
                if overwrite:
                    outputs[prefix + name] = (result.pk, None, started, finished)
                else:
                    outputs[prefix + name] = (result.pk, metadata.get("size", -1), result.start_ts.timestamp(), result.end_ts.timestamp())
    # Deleting the last result also rewrites the index. There need not
    # be any successful plugin outputs left to publish alongside it.
    outputs[prefix + CONSTANTS.JSONL_INDEX_FILENAME] = (None, None, started, time.time())
    return outputs


def replace_output(remote, name, source, existing, started, digest):
    from django.core.files import File
    from django.core.files.storage import FileSystemStorage

    if isinstance(remote, FileSystemStorage):
        import shutil
        from atomicwrites import atomic_write

        path = Path(remote.path(name))
        if path.is_symlink():
            raise FileExistsError(name)
        if started is not None and path.stat().st_mtime > started:
            # Recover a crash after publication but before the checkpoint.
            return compare_remote(remote, name, digest)
        with atomic_write(path, mode="wb", overwrite=True) as target:
            shutil.copyfileobj(source, target)
        return
    if not hasattr(remote, "replace"):
        from copy import copy

        # Django's save() picks a different filename on collision. A declared
        # replacement must keep the exact validated archive key. Set overwrite
        # options on a private copy so unrelated uploads keep their defaults.
        if hasattr(remote, "overwrite_files"):
            remote = copy(remote)
            remote.overwrite_files = True
        if hasattr(remote, "write_mode"):
            remote = copy(remote)
            remote.write_mode = "overwrite"
        if remote._save(name, File(source, name=name)) != name:
            raise OSError(f"Storage changed the archive key: {name}")
        return
    obj = existing.get(name) if existing else None
    # A delayed transfer of an earlier capture can have a newer LastModified
    # than the current capture. For verified capture outputs the hook decides
    # which bytes to publish. Still require the listed ETag so a concurrent
    # change after LIST fails instead of replacing a different object.
    if not obj or not obj.get("ETag") or (started is not None and obj["LastModified"].timestamp() > started):
        return compare_remote(remote, name, digest)
    if remote.replace(name, File(source, name=name), obj["ETag"]) != name:
        raise OSError(f"Storage changed the archive key: {name}")


def upload_file(storage, name, expected, existing, replacement=None, source_name=None, saved_hash=None):
    from django.core.files import File
    from archivebox.storage.s3 import ArchiveS3Storage

    remote = storage.remote
    path = Path(storage.path(source_name or name))
    # A local miss here must never re-upload the remote fallback.
    with path.open("rb") as source:
        if fingerprint(os.fstat(source.fileno())) != expected:
            raise OSError(f"Changed before upload: {name}")
        # A takeover can leave large, different versions on two nodes.
        # Reject unequal lengths from the fresh LIST before reading either
        # file. Equal sizes still require digest verification. Aliases have
        # no direct listing and explicit reruns can replace a different size.
        if not replacement and existing and isinstance(remote, ArchiveS3Storage) and not remote.gzip:
            listed = existing.get(name)
            if (
                listed
                and listed.get("Size") is not None
                and listed["Size"] != expected[2]
                and listed["Key"] == remote._normalize_name(name)
            ):
                raise FileExistsError(name)
        exists = name in existing if existing is not None else remote.exists(name)
        # Both timestamps must predate the hook, including ctime in case a
        # same-size edit restored mtime. Conflicts always compare actual bytes.
        if not exists and saved_hash and saved_hash[0] == expected[2] and max(expected[3], expected[4]) < saved_hash[1]:
            digest = saved_hash[2]
        else:
            saved_hash = None
            digest = hashlib.file_digest(source, "sha256").hexdigest()
            source.seek(0)
        if exists and replacement:
            replace_output(remote, name, source, existing, None, digest)
        elif exists and existing is not None and hasattr(remote, "verify_existing"):
            remote.verify_existing(name, bytes.fromhex(digest), existing.get(name))
        elif exists:
            compare_remote(remote, name, digest)
        else:
            try:
                saved = remote.save(name, File(source, name=name))
            except FileExistsError:
                # Conditional writes can fail after the SDK consumed the body.
                if saved_hash:
                    source.seek(0)
                    digest = hashlib.file_digest(source, "sha256").hexdigest()
                compare_remote(remote, name, digest)
            else:
                if saved != name:
                    raise OSError(f"Storage changed the archive key: {name}")
    if fingerprint(path.lstat()) != expected:
        raise OSError(f"Changed during upload: {name}")
    return digest


def upload_link(storage, name, target, existing, source_name, replacement):
    """Preserve symlink text independently of whether the target is cached here."""
    from django.core.files.base import ContentFile
    from django.core.files.storage import FileSystemStorage
    from archivebox.storage.s3 import ArchiveS3Storage

    remote = storage.remote
    data = os.fsencode(target)
    digest = hashlib.sha256(data).hexdigest()
    if isinstance(remote, FileSystemStorage) and source_name:
        # Only verified in-snapshot relative symlinks can be native on another
        # filesystem. A copied absolute symlink could read that host's own files.
        path = Path(remote.path(name))
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.parent.resolve() != path.parent:
            raise ValueError(name)
        try:
            path.symlink_to(target)
        except FileExistsError:
            if not path.is_symlink():
                raise
            if os.readlink(path) != target:
                if not replacement:
                    raise
                from tempfile import TemporaryDirectory

                # Never write through the old symlink, even momentarily. Rename
                # within the same filesystem so readers see either whole target.
                with TemporaryDirectory(dir=path.parent) as tmp:
                    pending = Path(tmp) / "symlink"
                    pending.symlink_to(target)
                    pending.replace(path)
        return digest

    # The existing rclone representation stores a symlink as one small
    # object. Keep the exact target, even for a chain, directory, cycle or
    # broken symlink. Only readers resolve it, checking containment at each hop.
    link = name + ArchiveS3Storage.link_suffix
    if link in existing if existing is not None else remote.exists(link):
        if replacement:
            replace_output(remote, link, ContentFile(data), existing, None, digest)
        else:
            compare_remote(remote, link, digest)
    elif name in existing if existing is not None else remote.exists(name):
        # A materialized object at this name would mask the symlink forever.
        raise FileExistsError(name)
    elif remote.save(link, ContentFile(data)) != link:
        raise OSError(f"Storage changed the archive key: {link}")
    return digest


def checkpoint_path(storage, capture):
    from archivebox.config.constants import CONSTANTS

    from archivebox.storage.cleanup import destination

    # Use the same backend identity as deletion, including non-S3 stores.
    target = [destination(), str(capture.pk), str(capture.output_dir)]
    key = hashlib.sha256(json.dumps(target).encode()).hexdigest()
    return CONSTANTS.CACHE_DIR / "storage" / key[:2] / f"{key}.json"


def read_checkpoint(path):
    try:
        data = json.loads(path.read_bytes())
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, ValueError):
        # Sealed rows and actual files are sufficient to reconstruct progress.
        return {}


def save_checkpoint(path, completed):
    from atomicwrites import atomic_write

    if not completed:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with atomic_write(path, overwrite=True, encoding="utf-8") as stream:
        json.dump(completed, stream, separators=(",", ":"))


# Reuse connections across captures. Only the supervising thread touches the ORM.
_uploads = ThreadPoolExecutor(max_workers=4, thread_name_prefix="archive-upload")
# A page of small response bodies used to wait through four waves of PUTs.
# Send one page concurrently (at most 16 MiB of small object bodies), while
# multipart transfers keep their separate pool and internal parallelism.
_small_s3_uploads = ThreadPoolExecutor(max_workers=UPLOAD_BATCH_SIZE, thread_name_prefix="archive-s3")


class UploadBusy(RuntimeError):
    """Another worker is already publishing this capture."""


def active_upload(key, *, local=False):
    from django.db.models.functions import Now
    from archivebox.machine.models import Machine, Process

    rows = Process.objects.filter(status=Process.StatusChoices.RUNNING, env__STORAGE_UPLOAD=key, retry_at__gt=Now())
    if local:
        machine = Machine.current_readonly(fields=["id"])
        return machine is not None and rows.filter(machine_id=machine.pk).exists()
    return rows.exists()


def settled_capture(capture):
    from archivebox.core.models import Snapshot

    # A queued page or an in-flight batch may predate a takeover and a
    # second seal of this UUID. Match the attempt whose files we walked.
    eligible = settled(type(capture)).filter(pk=capture.pk)
    if isinstance(capture, Snapshot):
        eligible = eligible.filter(fs_version=capture.fs_version, downloaded_at=capture.downloaded_at)
        if capture.downloaded_at is None:
            eligible = eligible.filter(modified_at=capture.modified_at)
    return eligible


@contextmanager
def upload_claim(capture, *, local=False):
    from archivebox.misc.db import notify_storage_upload, sqlite_immediate_transaction_mode
    from django.db import transaction
    from django.db.models.functions import Now
    from archivebox.crawls.locks import renew_process_claim
    from archivebox.machine.models import Process
    from archivebox.workers.models import ACTIVE_STATE_LEASE_SECONDS

    # Uploads must not occupy the crawler's lease while the bucket is slow.
    # Even a single SQLite collection can run a manual upload alongside the
    # worker. Reserve the writer only for the claim, never during object I/O.
    # Django clears the model's PK on deletion. The claim and its
    # completion notification must always refer to the same capture.
    pk = capture.pk
    key = f"{capture._meta.label_lower}:{pk}"
    process = Process.current()
    running = Process.objects.filter(status=Process.StatusChoices.RUNNING)
    owners = running.filter(env__STORAGE_UPLOAD=key)
    if local:
        # Only local workers share a checkpoint. Capture processes determine
        # the files each machine may publish, independently of scan order.
        # Deletion, moves and explicit maintenance still need to know about
        # all active writes before removing or renaming shared objects.
        owners = owners.filter(machine_id=process.machine_id)
    eligible = settled_capture(capture)
    with sqlite_immediate_transaction_mode("default"), transaction.atomic():
        if not eligible.select_for_update(no_key=True).exists():
            raise UploadBusy(key)
        if owners.select_for_update().exists() and owners.filter(retry_at__gt=Now()).exists():
            raise UploadBusy(key)
        # Keep inherited ConfigSet data out of the inline process environment.
        current = running.select_for_update().filter(pk=process.pk)
        previous, retry_at = current.values_list("env", "retry_at").get()
        current.update(env={**previous, "STORAGE_UPLOAD": key}, retry_at=Now() + timedelta(seconds=ACTIVE_STATE_LEASE_SECONDS))
    owner = owners.filter(pk=process.pk)
    try:
        with renew_process_claim(owner, name="storage-heartbeat") as lost:
            yield lost
            if lost.is_set():
                raise RuntimeError(f"Lost upload claim for {key}")
    finally:
        owner.update(env=previous, retry_at=retry_at)
        notify_storage_upload(pk)


def crawl_taken_over(crawl):
    from django.contrib.contenttypes.models import ContentType
    from archivebox.machine.models import ConfigSet, Process
    from archivebox.storage.cleanup import destination

    # Each runner records Crawl.config before starting its setup hooks. The
    # live Process claim is gone by upload time, but these rows still identify
    # the attempts that wrote separate crawl logs under the same archive key.
    attempts = ConfigSet.objects.filter(
        created_from_type=ContentType.objects.get_for_model(crawl),
        created_from_id=str(crawl.pk),
        created_from_label="Crawl.config",
    ).order_by("-created_at", "-pk")
    latest = attempts.values_list("process__machine_id", "process__machine__config___ARCHIVE_STORAGE_WORKER").first()
    machine_id = Process.current().machine_id
    if not latest or latest[0] == machine_id or latest[1] != destination():
        return False
    # Imported or moved files may be the only copy. Require evidence that
    # this machine ran an earlier attempt before leaving its log local.
    return attempts.filter(process__machine_id=machine_id).exists()


def local_upload_results(snapshot, prefix, *, other_processes=None):
    """Identify the machine for index.jsonl and the capture processes for individual paths."""
    from django.db.models import Q
    from django.db.models.functions import Coalesce
    from archivebox.config.constants import CONSTANTS
    from archivebox.machine.models import Process
    from archivebox.storage.cleanup import destination
    from archivebox.storage.models import File

    # An abandoned attempt can retain one result (e.g. a PDF) while its
    # screenshots were superseded. Only the last runner before sealing can
    # publish the tree. Late hooks do not transfer ownership of the manifest.
    local = Process.current().machine_id
    hooks = snapshot.process_set.filter(parent__isnull=False).filter(
        Q(machine_id=local) | Q(machine__config___ARCHIVE_STORAGE_WORKER=destination()),
    )
    # The hook's env vars inherit the runner's Crawl.config. Order by
    # that attempt even if a superseded process finished out of order.
    sealed = snapshot.downloaded_at or snapshot.modified_at
    attempt = Coalesce("config_set__parent__created_at", "created_at")
    writers = list(hooks.order_by(attempt.desc(), "-pk").values_list("pk", "machine_id", "created_at"))
    publisher = next((machine for _, machine, created in writers if created <= sealed), None)
    if other_processes is not None:
        other_processes.update(pk for pk, machine, _ in writers if machine != local)
    if publisher is None or publisher == local:
        return None
    if not File.objects.filter(snapshot=snapshot, path=prefix + CONSTANTS.JSONL_INDEX_FILENAME).exists():
        return set()
    return {pk for pk, machine, _ in writers if machine == local}


def upload_capture(capture, storage, since=0, *, candidates=None, previews=False, automatic=False, retry_since=None, progress=None) -> bool:
    """Return whether the worker can advance this directory's incremental scan."""
    with ExitStack() as stack:
        return _upload_capture(capture, storage, since, candidates, stack, previews, automatic or previews, retry_since, progress)


def _upload_capture(capture, storage, since, candidates, stack, previews, automatic, retry_since, progress):
    from abx_dl.output_files import guess_mimetype
    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.crawls.models import Crawl
    from archivebox.storage.cleanup import queue_peer_cleanup
    from archivebox.storage.inventory import file_process_id, file_record, output_mimetype, register_files, register_snapshots, storage_name
    from archivebox.storage.models import File
    from archivebox.storage.s3 import ArchiveS3Storage

    from archivebox.config.constants import CONSTANTS

    def report_work():
        # Checkpoint hits, cached previews and rejected ownership never
        # reach this point. Publish only while the worker is doing I/O.
        if progress and isinstance(capture, Snapshot):
            from archivebox.workers.archive_jobs import archive_progress

            job, counts = progress
            if not job.stdout:
                counts.setdefault("start", time.time())
                archive_progress(job, detail=Snapshot.extract_domain_from_url(capture.url), **counts)

    legacy = []
    upgrading = False
    if isinstance(capture, Snapshot):
        from .inventory import migrate_local, snapshot_roots

        root, *legacy = snapshot_roots(capture)
        # Cached previews on a cold peer don't establish a layout. Leave
        # them for the catalog pass; they are not failed local publications.
        if not root.is_dir() and not any(path.is_dir() and not path.is_symlink() for path in legacy):
            return False
        upgrading = capture.fs_migration_needed or any(path.is_dir() and not path.is_symlink() for path in legacy)
        if upgrading or not (root / CONSTANTS.JSONL_INDEX_FILENAME).is_file() and (root / CONSTANTS.JSON_INDEX_FILENAME).is_file():
            if previews:
                return False
            with upload_claim(capture):
                report_work()
                root = migrate_local(capture, automatic=automatic)
                if root is None:
                    return False
        if capture.fs_migration_needed or root.is_symlink() or root != capture.output_dir:
            raise ValueError(f"Unverified snapshot layout: {capture.pk}")
    else:
        root = capture.output_dir
        if not root.is_dir():
            return False
    checkpoint = checkpoint_path(storage, capture)
    marker = checkpoint.with_suffix(".rerun")
    # A second machine's previous scan can predate the takeover. An
    # overwrite needs the whole tree, including unchanged restored inputs.
    rerunning = isinstance(capture, Snapshot) and marker.exists()
    if rerunning:
        since = 0
    aliases = None if previews else {}
    paths = local_outputs(root, Path(storage.location), since=since, previews=previews, aliases=aliases)
    first = next(paths, None)
    if first is None and not aliases:
        if not since and not previews:
            checkpoint.unlink(missing_ok=True)
        # An incremental walk with no changes still has a valid prior scan.
        return bool(since)
    # A snapshot can contain thousands of keys with the same long prefix.
    # Only the suffix is needed because each checkpoint covers one root.
    prefix = root.relative_to(storage.location).as_posix() + "/"
    # Replay can leave a local screenshot or favicon with no upload history.
    # Claiming it on every scan competes with the producer and wakes readers
    # for an upload that never happened. A local rerun can publish on a peer.
    # This check can only decline work. Recheck under the claim before any PUT.
    completed = {} if previews else read_checkpoint(checkpoint)
    if not completed and isinstance(capture, Snapshot) and not rerunning:
        if local_upload_results(capture, prefix) == set():
            return False
        if automatic and not (root / CONSTANTS.JSONL_INDEX_FILENAME).is_file():
            if not File.objects.filter(snapshot=capture, path=prefix + CONSTANTS.JSONL_INDEX_FILENAME).exists():
                return False
    request = {}
    started = None
    claim = None
    if previews:
        # The main worker may have won the race since the notification.
        # Recheck under the same Process claim. Only a first publication
        # can start here, never resume, prune or replace an earlier upload.
        claim = stack.enter_context(upload_claim(capture, local=automatic))
        if checkpoint.exists() or marker.exists():
            return False
    # Only an unfiltered walk can establish that a previously uploaded file
    # disappeared. Do not prune on incremental, interrupted or failed walks.
    missing = set(completed) if not since else set()
    catalog = File.objects.using(capture._state.db)
    known = None
    partial_catalog = False
    owners = {}
    upload_hashes = {}
    processes = {}
    reruns = {}
    existing = None
    new = False
    failure = None
    total = last_used = 0
    native_paths = {}
    jobs = {}
    link_sizes = {}
    checkpoint_size = len(completed)
    checkpoint_changed = False
    permitted = None
    other_processes = set()
    overwrite = False
    peer_index = False
    index = prefix + CONSTANTS.JSONL_INDEX_FILENAME if isinstance(capture, Snapshot) else None
    manifest = None

    def finish_uploads(keep=0, *, publish=False):
        nonlocal failure, checkpoint_size, checkpoint_changed
        if not jobs and not manifest:
            return
        if claim is None or claim.is_set():
            raise UploadBusy(str(capture.pk))
        replaced = []
        published = []
        for job in as_completed(jobs):
            name, signature, replacement, relative = jobs.pop(job)
            try:
                digest = job.result()
            except Exception as exc:
                if relative in completed:
                    del completed[relative]
                    checkpoint_changed = True
                failure = failure or exc
            else:
                # A symlink's lstat size is the length of its target string.
                # HTTP ranges need the body size. Dangling symlinks still belong
                # in the mirror, but there are no bytes to serve under them.
                size = link_sizes.get(relative, signature[2])
                if size is not None and known is not None and name not in known:
                    published.append((name, size))
                elif size is not None and known is not None:
                    # A conflict must leave the published metadata untouched.
                    # Incremental uploads may only have the catalog, without
                    # the complete set of manifests loaded on a first pass.
                    info = owners.get(relative, (None, {}))[1]
                    mime = output_mimetype(relative, info or {"mimetype": known[name][1]})
                    if replacement is not None or known[name] != (size, mime):
                        fields = {"size": size, "mimetype": mime}
                        if replacement is not None:
                            replaced.append(name)
                            fields["archiveresult_id"] = replacement[0]
                            fields["process_id"] = file_process_id(processes, relative, replacement[0])
                        catalog.filter(snapshot=capture, path=name).update(**fields)
                # The target may upload after its symlink. Save the checkpoint
                # but create the storage_file row when the target appears,
                # even though lstat on the symlink has not changed.
                completed[relative] = [*signature, digest if size is not None else ""]
                checkpoint_changed = True
            if len(jobs) <= keep:
                break
        # A File must describe verified bytes. Register successful siblings
        # together before checkpointing, never the proposed batch before PUT.
        if published:
            if partial_catalog:
                # Unchanged conflicts need no manifests. Fetch the producers
                # only once the previously rejected object actually publishes.
                register_snapshots([capture], ArchiveResult, File, capture._state.db, known={}, owners=owners, processes=processes)
            register_files(
                [file_record(capture.pk, name, name.removeprefix(prefix), size, owners, processes) for name, size in published],
                File,
                capture._state.db,
            )
        if publish and manifest and failure is None:
            if claim is None or claim.is_set() or not settled_capture(capture).exists():
                raise UploadBusy(str(capture.pk))
            name, signature, replacement, source_name = manifest
            try:
                digest = upload_file(storage, name, signature, existing, replacement, source_name)
                if known is not None and name in known:
                    catalog.filter(snapshot=capture, path=name).update(size=signature[2])
                    replaced.append(name)
                else:
                    register_files(
                        [dict(snapshot_id=capture.pk, archiveresult_id=None, path=name, size=signature[2], mimetype=guess_mimetype(name))],
                        File,
                        capture._state.db,
                    )
            except Exception as exc:
                failure = exc
            else:
                completed[CONSTANTS.JSONL_INDEX_FILENAME] = [*signature, digest]
                checkpoint_changed = True
        if replaced:
            # One queue entry per peer and batch, only after successful
            # publication. Local reads never need to ask another machine.
            queue_peer_cleanup(capture, replaced=replaced)
        # Every checkpoint rewrites the whole inventory. Doubling the number
        # of saved entries between writes keeps total disk traffic linear.
        # A restart compares uncheckpointed objects against the bucket. Flush
        # replacements immediately and always persist the final partial batch.
        # An unchanged remote conflict has to be rechecked, but rewriting
        # and fsyncing every successful sibling cannot resolve it. Carry
        # changes across batches even when the last batch entirely fails.
        if checkpoint_changed and (not keep or replaced or len(completed) >= 2 * checkpoint_size):
            save_checkpoint(checkpoint, completed)
            checkpoint_size = len(completed)
            checkpoint_changed = False

    def written_here(relative):
        # A partial rerun can change just one path on a different machine.
        # Even the machine publishing index.jsonl can hold a restored copy.
        # Use exactly the same producer as File.process_id, including for
        # side files and symlinks. Never let the order of scans select it.
        owner = owners.get(relative, (None,))[0]
        process = file_process_id(processes, relative, owner)
        if permitted is None:
            return process not in other_processes
        return process in permitted or (peer_index and relative == CONSTANTS.JSONL_INDEX_FILENAME)

    def replacement_for(name, signature, size):
        # A scan, restore or ordinary edit cannot authorize an overwrite.
        # Match the local change to the capture interval and the result that
        # still owns this path. For symlinks the manifest describes the body,
        # while lstat describes the symlink itself, including its own ctime.
        result = reruns.get(name)
        if started and isinstance(capture, Crawl) and name.removeprefix(prefix) in completed:
            result = (None, None, started, capture.modified_at.timestamp())
        if not result or (result[1] is not None and result[1] != size):
            return None
        if result[0] is not None and owners.get(name.removeprefix(prefix), (None,))[0] != result[0]:
            return None
        return result if result[2] <= signature[4] / 1e9 <= result[3] else None

    def pending_files():
        nonlocal total, last_used
        for source_name, info in chain((first,), paths) if first is not None else paths:
            signature = fingerprint(info)
            # Checkpoints describe the actual local directory entry, even
            # when the catalog needs a UTF-8 representation for that path.
            relative = source_name.removeprefix(prefix)
            missing.discard(relative)
            if candidates is not None and isinstance(capture, Snapshot) and info.st_nlink == 1:
                if "/" in relative and not relative.startswith("hashes/"):
                    # Keep only exceptional names from this trusted directory walk.
                    # Never reconstruct a local deletion path from checkpoint JSON.
                    catalog_name = storage_name(source_name)
                    if catalog_name != source_name:
                        native_paths[catalog_name] = source_name
                    total += info.st_size
                    last_used = max(last_used, info.st_atime, info.st_mtime, info.st_ctime)
            # Existing metadata-only checkpoints are still valid for
            # incremental scans. Verify them against remote storage before
            # admitting files to eviction on a full cache-limited pass.
            prior_signature = completed.get(relative, [])
            if (
                not isinstance(prior_signature, list)
                or prior_signature[:5] != signature
                or (candidates is not None and len(prior_signature) != 6)
                # A restart between manifest publication and catalog cleanup
                # must still finish the same overwrite under its upload claim.
                or (rerunning and source_name == index)
            ):
                name = storage_name(source_name)
                if name != source_name:
                    # A literal percent-escaped name may also exist (including
                    # a peer restore). Never schedule two PUTs for one key.
                    alias = Path(storage.path(name))
                    if os.path.lexists(alias):
                        if not stat.S_ISREG(alias.lstat().st_mode) or alias.resolve() != alias:
                            raise FileExistsError(name)
                        with alias.open("rb") as saved, open(storage.path(source_name), "rb") as source:
                            if hashlib.file_digest(saved, "sha256").digest() != hashlib.file_digest(source, "sha256").digest():
                                raise FileExistsError(name)
                        continue
                yield name, signature, source_name

    # Batch after checkpoint filtering so a few late files scattered among
    # thousands of unchanged siblings share one lease check before transfer.
    batch_size = UPLOAD_BATCH_SIZE
    for batch in batched(pending_files(), batch_size):
        # A page can take time to drain. A plugin rerun may now hold the lease.
        if not settled_capture(capture).exists():
            finish_uploads()
            return False
        if claim is None:
            claim = stack.enter_context(upload_claim(capture, local=automatic))
            if isinstance(capture, Crawl) and crawl_taken_over(capture):
                return False
            request = read_checkpoint(marker)
            started = request.get("started")
        if claim is None or claim.is_set():
            raise RuntimeError(f"Lost upload claim for {capture.pk}")
        if isinstance(capture, Snapshot):
            if known is None:
                # Check once under the claim, before catalog changes or PUTs.
                # Explicit migrations, reruns and deletions can run on a peer.
                # A CLI upload and a local rerun marker grant no ownership
                # over siblings from an abandoned attempt. A result deletion
                # after publication may rewrite the index on a peer.
                permitted = local_upload_results(capture, prefix, other_processes=other_processes)
                peer_index = (
                    permitted is not None
                    and started
                    and not request.get("overwrite")
                    and started >= (capture.downloaded_at or capture.modified_at).timestamp()
                    and catalog.filter(snapshot=capture, path=index).exists()
                )
                if permitted == set() and not peer_index:
                    return False
                if started:
                    overwrite = bool(
                        permitted is None
                        and request.get("overwrite")
                        and capture.downloaded_at
                        and capture.downloaded_at.timestamp() >= started,
                    )
                    reruns = rerun_outputs(capture, started, prefix, overwrite=overwrite)
                known = {}
                # The root manifest has no hook owner. Checking it alone needs
                # its live catalog row and remote bytes, even on a full pass,
                # but never the output_files or File rows of its siblings.
                index_only = automatic and not upgrading and len(batch) == 1 and batch[0][0] == index
                resume = permitted is None and not other_processes and bool(completed) and not started
                # After a takeover, a handful of conflicting files can outlive
                # thousands of successful uploads. Recheck those keys against
                # live metadata without transferring every sibling on each pass.
                # A short batch exhausted the walk. New paths, new results and
                # explicit reruns still need the complete inventory and owners.
                partial_catalog = (resume and index_only) or (
                    retry_since is not None
                    and resume
                    and len(batch) < batch_size
                    and capture.modified_at < retry_since
                    # An already registered path can still be a new local
                    # inventory. Use the same ctime as the checkpoint walk.
                    and all(signature[4] < retry_since.timestamp() * 1e9 for _, signature, _ in batch)
                    and not ArchiveResult.objects.using(capture._state.db).filter(snapshot=capture, modified_at__gte=retry_since).exists()
                )
                if partial_catalog:
                    names = [name for name, _, _ in batch]
                    rows = catalog.filter(snapshot=capture, path__in=names).values_list("path", "size", "mimetype")
                    known = {path: (size, mime) for path, size, mime in rows}
                else:
                    registered = register_snapshots(
                        [capture],
                        ArchiveResult,
                        File,
                        capture._state.db,
                        known=known,
                        owners=owners,
                        processes=processes,
                        upload_hashes=None if previews else upload_hashes,
                    )
                    new = (
                        not completed
                        and not started
                        and not upgrading
                        and capture.pk not in registered
                        and capture.fs_version == Snapshot._fs_current_version()
                        and capture.pk.version == 7
                        and not root.is_symlink()
                    )
                remote = storage.remote
                # A cold restored preview can be the only file on a peer.
                # Only a first publication of a known local tree needs to
                # check for pre-existing legacy keys. Never PUT via an alias.
                if permitted is None and (
                    upgrading
                    or (not new and not completed and not previews and (root / CONSTANTS.JSONL_INDEX_FILENAME).is_file())
                    or (not new and isinstance(remote, ArchiveS3Storage) and remote.snapshot_root(prefix[:-1]) != prefix[:-1])
                ):
                    # A migration may have moved the local directory while a
                    # previous installation still has objects under its old key.
                    from .move import move_snapshot

                    def check():
                        if (
                            claim is None
                            or claim.is_set()
                            or not settled(Snapshot).filter(pk=capture.pk, modified_at=capture.modified_at).exists()
                        ):
                            raise UploadBusy(str(capture.pk))

                    prefixes = [path.relative_to(storage.location).as_posix() + "/" for path in (root, *legacy)]
                    listed = move_snapshot(remote, prefixes, check=check, require_index=False)
                    if isinstance(remote, ArchiveS3Storage):
                        # The move already verified this prefix under our
                        # upload claim. Reuse that LIST for every upload page.
                        existing = remote.existing_outputs(prefix, listed=listed)
            if previews:
                # Metadata directories can also contain browser scratch files.
                # Only result-owned inputs and the original list covers qualify.
                covers = list_preview_files()
                batch = tuple(
                    item for item in batch if (relative := item[0].removeprefix(prefix)) in owners or relative.partition("/")[0] in covers
                )
                if not batch:
                    continue
            if permitted is not None or other_processes:
                batch = tuple(item for item in batch if written_here(item[2].removeprefix(prefix)))
                if not batch:
                    continue
        report_work()
        # Reuse the prefix inventory across batches, including the empty
        # inventory for a first upload.
        if existing is None and hasattr(storage.remote, "existing_outputs"):
            # A short first batch exhausted the walk. With one late file
            # we only need its key and any stored link, even on a retry.
            listing = prefix
            if not new and not overwrite and not aliases and len(batch) == 1 and isinstance(storage.remote, ArchiveS3Storage):
                listing = storage.remote.listing_prefix(prefix, batch[0][0])
            existing = storage.remote.existing_outputs(listing, new=new)
            # A new UUID needs no alias probe, but the worker can die
            # between a PUT and its first checkpoint. Without conditional
            # creates, check that prefix once before sending any bytes.
            if new and not storage.remote.if_none_match:
                existing = storage.remote.existing_outputs(listing)
        if not jobs:
            # An exception while scanning the next page must still drain the
            # outstanding transfers before the Process releases its claim.
            stack.callback(wait, jobs)
        for name, signature, source_name in batch:
            replacement = replacement_for(name, signature, signature[2])
            # Publish a new manifest last. Otherwise a catalog scan could
            # register a partial upload after a crash, or a follower could
            # index previews alone while the body is still queued.
            if name == index and known is not None and (name not in known or replacement):
                manifest = name, signature, replacement, source_name
                continue
            pool = _small_s3_uploads if signature[2] <= SMALL_UPLOAD_BYTES and isinstance(storage.remote, ArchiveS3Storage) else _uploads
            relative = source_name.removeprefix(prefix)
            job = pool.submit(upload_file, storage, name, signature, existing, replacement, source_name, upload_hashes.get(relative))
            jobs[job] = (name, signature, replacement, relative)
        # Refill while the last requests are still in flight. Keep a page
        # of work for the small-object pool across database round trips,
        # queuing only paths and fingerprints, never payloads.
        if len(jobs) > batch_size:
            finish_uploads(keep=batch_size)
    links = {}
    if aliases:
        from .backends import valid_name

        # Reconcile symlinks on the ordinary background pass, even if every
        # regular file was checkpointed by a previous version. No new seal,
        # recapture, page visit or operator action should be required.
        finish_uploads()
        for alias, (target, signature) in aliases.items():
            missing.discard(alias)
            # Work on names only. A body can already be remote-only. Following
            # a dangling symlink locally cannot distinguish eviction from loss.
            key = alias
            seen = set()
            while key in aliases and key not in seen:
                seen.add(key)
                key = os.path.normpath(os.path.join(os.path.dirname(key), aliases[key][0]))
                if not valid_name(key):
                    key = ""
                    break
            previous = completed.get(alias, [])
            # If the target belongs to an older snapshot, a previous upload
            # may have saved the symlink without creating a storage_file row.
            # Check again even if the symlink itself has not changed.
            shared = ""
            if not key and isinstance(capture, Snapshot) and not os.path.isabs(target):
                destination = os.path.normpath(os.path.join(os.path.dirname(prefix + alias), target))
                if valid_name(destination) and not destination.startswith(prefix):
                    shared = destination
            if key in completed and key not in seen and "/" in key and "/" in alias:
                links.setdefault(key, []).append((root / alias, root / alias.split("/", 1)[0], target))
            if (previous[:5] == signature and (previous[5] or (not shared and key not in completed))) or failure:
                continue
            if claim is None:
                claim = stack.enter_context(upload_claim(capture, local=automatic))
                if not settled_capture(capture).exists():
                    return False
                if isinstance(capture, Snapshot):
                    permitted = local_upload_results(capture, prefix, other_processes=other_processes)
                    if permitted == set():
                        return False
                elif crawl_taken_over(capture):
                    return False
            if claim.is_set():
                raise UploadBusy(str(capture.pk))
            # A scan may only need to upload missing symlinks. Load
            # storage_file rows once, including evicted targets, and reuse
            # the same publication/checkpoint machinery as regular files.
            if isinstance(capture, Snapshot) and (known is None or partial_catalog):
                known = {}
                register_snapshots([capture], ArchiveResult, File, capture._state.db, known=known, owners=owners, processes=processes)
                partial_catalog = False
            if not written_here(alias):
                continue
            report_work()
            if existing is None and hasattr(storage.remote, "existing_outputs"):
                existing = storage.remote.existing_outputs(prefix)
            name = storage_name(prefix + alias)
            source_name = storage_name(prefix + key) if key and key not in seen else None
            size = None
            if source_name:
                if key in completed:
                    size = completed[key][2]
                elif known and source_name in known:
                    size = known[source_name][0]
                if size is not None:
                    mime = output_mimetype(key, owners.get(key, (None, {}))[1])
                    owners[alias] = (owners.get(alias, (None,))[0], {"mimetype": mime})
            elif shared:
                from .inventory import shared_file_size

                # Keep the portable marker even on filesystem stores. A
                # native symlink here could bypass the other snapshot's policy.
                size = shared_file_size(prefix, name, shared, {name: target})
            link_sizes[alias] = size
            replacement = replacement_for(name, signature, size)
            job = _small_s3_uploads.submit(
                upload_link,
                storage,
                name,
                target,
                existing,
                source_name if size is not None else None,
                replacement,
            )
            jobs[job] = (name, signature, replacement, alias)
            if len(jobs) > batch_size:
                finish_uploads(keep=batch_size)
    finish_uploads(publish=True)
    if failure:
        raise failure
    if missing:
        for name in missing:
            completed.pop(name, None)
        save_checkpoint(checkpoint, completed)
    if overwrite and not since and known and CONSTANTS.JSONL_INDEX_FILENAME in completed:
        # The old worker may have registered files it never uploaded. Only
        # the winning full capture can retire those rows. Reuse its complete
        # walk and bucket listing so remote-only and late outputs survive.
        absent = known.keys() - {storage_name(prefix + relative) for relative in completed}
        stale = [
            name
            for name in absent
            if name.startswith(prefix) and not (name in existing if existing is not None else storage.remote.exists(name))
        ]
        for names in batched(stale, 500):
            if claim is None or claim.is_set() or not settled_capture(capture).exists():
                raise UploadBusy(str(capture.pk))
            catalog.filter(snapshot=capture, path__in=names).delete()
    if started:
        marker.unlink(missing_ok=True)
    if total and candidates is not None:
        candidates.append((last_used, capture.pk, total, checkpoint, native_paths, links))
    return True


def sealed_without_lease(model):
    from django.db.models import Q

    # Explicit plugin reruns can be pending on an already sealed snapshot.
    return model.objects.filter(status=model.StatusChoices.SEALED, retry_at__isnull=True).annotate(
        has_retry_plugins=Q(config__RETRY_PLUGINS__0__isnull=False),
    )


def settled(model):
    return sealed_without_lease(model).filter(has_retry_plugins=False)


def upload(kind, pk):
    from django.core.exceptions import ImproperlyConfigured
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl
    from archivebox.storage.backends import archive_storage

    storage = archive_storage()
    if storage.remote is None:
        raise ImproperlyConfigured("Configure remote storage in /admin/storage/setup/ before uploading")
    capture = settled({"crawl": Crawl, "snapshot": Snapshot}[kind]).get(pk=pk)
    if kind == "crawl":
        if capture.snapshot_set.exclude(pk__in=settled(Snapshot).values("pk")).exists():
            raise ValueError("Crawl contains unsettled snapshots")
        snapshots = capture.snapshot_set.select_related("crawl__created_by").order_by("pk")
        remaining = snapshots
        while page := list(remaining[:64]):
            for snapshot in page:
                try:
                    upload_capture(snapshot, storage)
                except UploadBusy:
                    # A peer publishing this snapshot does not own its siblings.
                    logger.info("Skipping active snapshot upload %s", snapshot.pk)
            remaining = snapshots.filter(pk__gt=page[-1].pk)
    upload_capture(capture, storage)


def with_snapshot_paths(rows):
    # Checkpoint names include the full output path, including the crawl
    # owner's username. Load its components together without the crawl body.
    return rows.select_related("crawl__created_by").only(
        "id",
        "url",
        "fs_version",
        "bookmarked_at",
        "modified_at",
        "downloaded_at",
        "timestamp",
        "created_at",
        "crawl__created_by__username",
    )


def local_capture_pages(rows, progress=None):
    from uuid import UUID
    from archivebox.config.constants import CONSTANTS
    from archivebox.core.models import Snapshot
    from archivebox.core.rescan import _directories, capture_directories

    # A shared DB can be much larger than the local working set. Walk
    # directory names only. The DB still decides eligibility and ownership,
    # and upload_capture validates the canonical path before touching files.
    snapshots = rows.model is Snapshot
    kind = CONSTANTS.SNAPSHOTS_DIR_NAME if snapshots else CONSTANTS.CRAWLS_DIR_NAME
    from django.db.models import Exists, F, OuterRef

    candidates = None
    if snapshots:
        from .maintenance import root_indexes
        from .models import File

        # A restart loses seal notifications. Discover interrupted uploads
        # across local pages before revisiting completed trees. UUID order is
        # admission order, so the oldest unfinished seal can be many pages back.
        files = File.objects.filter(snapshot_id=OuterRef("pk"))
        # The root manifest is published without an ArchiveResult. Exclude
        # plugin output before evaluating the path suffix on large captures.
        manifests = root_indexes(files.filter(archiveresult_id=None))
        candidates = rows.annotate(published=Exists(manifests)).order_by()
    seen = {}
    interrupted = {}
    for batch in batched(capture_directories(kind), 256):
        paths = {}
        for path in batch:
            try:
                pk = UUID(path.name)
            except ValueError:
                continue
            if pk not in seen:
                paths[pk] = path
        if candidates is not None:
            # Static files may have no preview at all. Resume when the local
            # manifest is ready but unpublished. Only stat missing manifests,
            # so imports and empty directories still yield to live seals.
            for pk, modified, retry, published in candidates.filter(pk__in=paths).values_list(
                "pk",
                "modified_at",
                "has_retry_plugins",
                "published",
            ):
                if retry:
                    continue
                seen[pk] = None
                if not published and (paths[pk] / CONSTANTS.JSONL_INDEX_FILENAME).is_file():
                    interrupted[pk] = modified
        else:
            seen.update(dict.fromkeys(paths))
            yield rows.filter(pk__in=paths)
    if snapshots:
        # Discovery already has the local working set. Give every page
        # the same total without another walk, SQL count or job history.
        if progress is not None:
            progress["total"] = len(seen)
        # Keep only IDs between queries. Recheck eligibility when loading the
        # page because another worker may have requeued a capture meanwhile.
        for batch in batched(sorted(interrupted, key=interrupted.__getitem__), 256):
            yield rows.filter(pk__in=batch).annotate(resume_from=F("modified_at")).order_by("modified_at", "-pk")
        for batch in batched((pk for pk in seen if pk not in interrupted), 256):
            yield rows.filter(pk__in=batch)

        # A move can leave both paths behind. Process the snapshot once
        # so its bytes are counted only once toward cache eviction.
        timestamps = (p.name for p in _directories(CONSTANTS.ARCHIVE_DIR) if p.name.replace(".", "", 1).isdigit())
        for batch in batched(timestamps, 256):
            page = [row for row in rows.filter(timestamp__in=batch) if row.pk not in seen]
            if progress is not None:
                progress["total"] += len(page)
            yield page


def sealed_captures(since, retry, *, models=None, progress=None):
    from django.db.models import Q
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl

    for model in models or (Snapshot, Crawl):
        # PostgreSQL drastically underestimates how many rows lack a JSON
        # key. Filtering on it here can scan and sort the entire collection
        # for every page. Project just the flag so the primary key drives LIMIT.
        rows = sealed_without_lease(model)
        if since is not None:
            # Failed captures need another turn even without a model change.
            rows = rows.filter(Q(modified_at__gte=since) | Q(pk__in=[pk for cls, pk in retry if cls is model]))
        # Limit each query to one page. An iterator with an open database cursor
        # can hold a SQLite read transaction throughout a slow remote upload.
        if model is Snapshot:
            rows = with_snapshot_paths(rows)
        else:
            rows = rows.select_related("created_by").only("id", "created_at", "urls", "created_by__username")
        rows = rows.order_by("-pk")
        if since is None:
            for page in local_capture_pages(rows, progress):
                yield from (capture for capture in page if not capture.has_retry_plugins)
            continue
        remaining = rows
        while page := list(remaining[:256]):
            # A whole page may be awaiting reruns. Advance past the last row
            # read, even if no row on this page was eligible for upload.
            # A seal reaches every machine sharing the database. Unlike
            # the periodic walk, this query has no evidence of local files.
            # Check only directory presence here. Deep changes (even late
            # symlinks) need a worker walk, never infer them from root mtime.
            from .inventory import snapshot_roots

            for capture in page:
                if capture.has_retry_plugins:
                    continue
                paths = snapshot_roots(capture) if model is Snapshot else (capture.output_dir,)
                if any(path.is_dir() and not path.is_symlink() for path in paths):
                    if progress is not None and model is Snapshot:
                        progress["total"] += 1
                    yield capture
                else:
                    retry.discard((model, capture.pk))
            remaining = rows.filter(pk__lt=page[-1].pk)


def remove_uploaded(path, info, digest, *, aliases=()):
    from uuid import uuid4

    # Rename changes ctime. Pin the local inode and compare its contents
    # across the rename so a writer restoring size and mtime cannot fool us.
    # This only runs for eviction and never reads from the bucket.
    with path.open("rb") as source:
        if fingerprint(os.fstat(source.fileno())) != fingerprint(info):
            return False
        if hashlib.file_digest(source, "sha256").hexdigest() != digest:
            return False
        if fingerprint(os.fstat(source.fileno())) != fingerprint(info):
            return False
        # Browsing links are local views of a single uploaded body. Retire
        # them first so an interruption cannot leave links without a target.
        for alias, plugin, target in aliases:
            try:
                if alias.parent.resolve() != alias.parent or os.readlink(alias) != target:
                    continue
                alias.unlink()
            except FileNotFoundError:
                continue
            for directory in alias.parents:
                if directory == plugin:
                    break
                try:
                    directory.rmdir()
                except OSError:
                    break
        staged = path.with_name(f".archivebox-{uuid4().hex}")
        path.rename(staged)
        removed = False
        try:
            current = staged.lstat()
            if fingerprint(current)[:-1] != fingerprint(info)[:-1] or current.st_nlink != 1:
                return False
            source.seek(0)
            if hashlib.file_digest(source, "sha256").hexdigest() != digest or fingerprint(staged.lstat()) != fingerprint(current):
                return False
            staged.unlink()
            removed = True
            return True
        finally:
            if not removed:
                # Never overwrite another producer's replacement. Keep the
                # displaced entry for recovery if the original path is busy.
                try:
                    os.link(staged, path, follow_symlinks=False)
                except OSError:
                    logger.exception("Retained concurrent write to %s at %s", path, staged)
                else:
                    staged.unlink()


def trim_snapshot(storage, pk, checkpoint, excess, cutoff, *, native_paths=None, aliases=None):
    from django.db import connections
    from django.db.models import Exists

    from archivebox.core.models import Snapshot
    from archivebox.storage.models import File

    rows = settled(Snapshot).filter(pk=pk)
    snapshot = with_snapshot_paths(rows).first()
    if snapshot is None or checkpoint_path(storage, snapshot) != checkpoint:
        return 0
    root = snapshot.output_dir
    resolved_root = root.resolve()
    if resolved_root != Path(storage.location).resolve() / root.relative_to(storage.location):
        return 0
    completed = read_checkpoint(checkpoint)
    # The upload walk already validated the target and recorded the original
    # symlink text. Recheck that text before unlinking, even for multi-hop aliases.
    links = aliases or {}
    # Walk trusted catalog rows, never paths supplied by a cache file. Keep
    # manifests, crawl metadata, hardlinks and uncatalogued outputs local.
    # Carry the primary key into the final check. Looking up each path by
    # snapshot alone repeatedly scans thousands of sibling response files.
    prefix = root.relative_to(storage.location).as_posix() + "/"
    catalog = File.objects.filter(snapshot=snapshot)
    # Joining all results here can repeat a full snapshot index scan per hook.
    # Check ownership only on the individual row immediately before removal.
    outputs = catalog.filter(archiveresult__isnull=False).values_list("pk", "path", "size")
    # Old checkpoints often retain only sidecars. Avoid transferring thousands
    # of already evicted paths. For larger inventories use the snapshot index
    # alone so the IN list stays within SQLite's parameter budget.
    if len(completed) <= 256:
        from archivebox.storage.inventory import storage_name

        # Checkpoints use native filenames. A truncated wget character would
        # otherwise prevent the database driver from encoding the entire query.
        outputs = outputs.filter(path__in=[storage_name(prefix + name) for name in completed])
    # A single page can have thousands of responses. Compile the ownership
    # and lease checks once, but execute them afresh for every removal so a
    # takeover or catalog change takes effect even halfway through this loop.
    eligible = catalog.filter(Exists(rows), archiveresult__snapshot=snapshot).order_by().values("pk")
    db = connections[eligible.db]
    table = db.ops.quote_name(File._meta.db_table)
    sql, params = eligible.query.get_compiler(using=eligible.db).as_sql()
    sql += f' AND {table}."id" = %s AND {table}."path" = %s AND {table}."size" = %s'
    freed = 0
    # Within the oldest capture, reclaim the largest files first. A single
    # PDF can satisfy the excess without touching thousands of small assets.
    for file_id, name, size in outputs.order_by("-size"):
        source_name = native_paths.get(name, name) if native_paths else name
        key = source_name.removeprefix(prefix)
        if not size or key not in completed:
            continue
        if source_name != name and os.path.lexists(storage.path(name)):
            # A peer restore can leave a literal escaped name beside the
            # native file. Preserve both when the catalog key is ambiguous.
            continue
        path = Path(storage.path(source_name))
        if not path.is_relative_to(root) or path.resolve() != resolved_root / path.relative_to(root):
            continue
        relative = path.relative_to(root)
        if len(relative.parts) < 2 or relative.parts[0] == "hashes":
            continue
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != size:
            continue
        signature = completed[key]
        if not isinstance(signature, list) or len(signature) != 6:
            continue
        if max(info.st_atime, info.st_mtime, info.st_ctime) > cutoff or fingerprint(info) != signature[:5]:
            continue
        # The upload already succeeded for this destination and fingerprint.
        # Recheck only local state in case a rerun or writer took over.
        # Check both conditions in the same database snapshot. A separate
        # query per condition doubles network round trips to a remote index
        # and leaves a window for a rerun between the two checks.
        with db.cursor() as cursor:
            cursor.execute(sql, (*params, File._meta.pk.get_db_prep_value(file_id, db), name, size))
            current = cursor.fetchone()
        if current is None:
            if not rows.exists():
                break
            continue
        if fingerprint(path.lstat()) != signature[:5]:
            continue
        if not remove_uploaded(path, info, signature[5], aliases=links.get(key, ())):
            continue
        completed.pop(key)
        freed += size
        if freed >= excess:
            break
    # Progress only describes files still on disk. Avoid retaining a second
    # inventory of every remote object after the working set shrinks.
    if freed:
        save_checkpoint(checkpoint, completed)
    return freed


def scan_uploads(captures, *, previews=False):
    """Discovery only. Persist one local job per page, never one per file."""
    from archivebox.machine.models import Process
    from archivebox.workers.archive_jobs import enqueue_storage_upload

    for page in batched(captures, 256):
        # Standalone storage workers need the same registered parent as
        # the runner. Empty incremental scans must not write Process rows.
        Process.current()
        job = enqueue_storage_upload(page, previews=previews)
        # The query annotation is a scheduling hint only. A recovered job
        # was itself interrupted, so prioritize its whole page on restart.
        yield job, {row.pk for row in page if hasattr(row, "resume_from")}


def queued_uploads(jobs, *, previews=False, progress=None):
    from uuid import UUID
    from django.db.models.functions import Now
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl
    from archivebox.machine.models import Process
    from archivebox.storage.cleanup import destination, storage_claim
    from archivebox.workers.archive_jobs import (
        UPLOAD_WORKER_TYPE,
        PREVIEW_WORKER_TYPE,
    )

    # Resume a worker interrupted after enqueue, including a page claimed
    # before a restart. Never take a page from another machine or bucket.
    kind = PREVIEW_WORKER_TYPE if previews else UPLOAD_WORKER_TYPE
    target = destination()
    pending = Process.objects.filter(
        machine_id=Process.current().machine_id,
        worker_type=kind,
        status="queued",
        retry_at__lte=Now(),
        cmd__0=target,
    ).order_by("retry_at", "pk")
    # Evaluate before enqueue so a new page cannot appear in both streams.
    # The worker pulls one page at a time, keeping the queue bounded even
    # when discovery is much faster than a multi-gigabyte transfer.
    resumed = list(pending[:50])
    # After a restart, these jobs run before discovery yields its first
    # page. Count their existing inputs once until the scanner supplies
    # the full total. A resumed job inside a pass shares that pass's count.
    if progress is not None and not progress["total"]:
        progress["total"] = sum(item.startswith(f"{Snapshot._meta.label_lower}:") for job in resumed for item in job.cmd[1:])
    for job, interrupted in chain(((job, None) for job in resumed), jobs):
        with storage_claim(job) as lost:
            if lost is None:
                continue
            ids = [item.split(":", 1) for item in job.cmd[1:]]
            rows = {}
            for model in (Snapshot, Crawl):
                keys = [UUID(pk) for label, pk in ids if label == model._meta.label_lower]
                if keys:
                    ready = settled(model).filter(pk__in=keys)
                    ready = with_snapshot_paths(ready) if model is Snapshot else ready.select_related("created_by")
                    rows.update(((model._meta.label_lower, row.pk), row) for row in ready)
            for label, pk in ids:
                if lost.is_set():
                    raise UploadBusy(str(job.pk))
                if capture := rows.get((label, UUID(pk))):
                    try:
                        yield job, capture, interrupted is None or capture.pk in interrupted
                    finally:
                        # The next item may be entirely checkpointed.
                        job.stdout = ""


def reconcile(storage, verified, *, since=None, retry=None, max_bytes=0, min_age=300, wait=None, progress=None):
    from archivebox.config.constants import CONSTANTS
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl
    from django.utils import timezone

    if retry is None:
        retry = set()
    if since is None:
        # Full scans revisit every local file anyway. Rebuild both sets so
        # deleted and requeued captures cannot accumulate for the worker's life.
        retry.clear()
        verified.clear()

    def incremental(since):
        # A full scan can last minutes. Drain seals that arrived after their
        # page passed, even if their index timestamp precedes this scan.
        if wait is not None:
            retry.update((Snapshot, pk) for pk in wait(0))
        return reconcile(storage, verified, since=since, retry=retry, progress=progress)

    started = timezone.now()
    candidates = [] if max_bytes > 0 and since is None else None
    oldest = []
    excess = -max_bytes
    cutoff = started.timestamp() - min_age
    next_poll = time.monotonic() + 2

    # Finish each set of snapshot pages before discovering crawl directories.
    # A restart during crawl discovery must not postpone cache eviction.
    # Servicing new seals during a long upload is still the same worker
    # pass. Keep one counter, including while recovering an expired claim.
    if progress is None:
        progress = {"done": 0, "total": 0}
    jobs = chain.from_iterable(
        scan_uploads(sealed_captures(since, retry, models=(model,), progress=progress)) for model in (Snapshot, Crawl)
    )
    for job, capture, resuming in queued_uploads(jobs, progress=progress):
        # Each incremental pass drains an entire batch of newer seals. Don't
        # let that queue jump ahead of every interrupted upload after restart.
        # Imports and cache checks still yield, and previews run independently.
        if since is None and not resuming and time.monotonic() >= next_poll:
            started = incremental(started)
            next_poll = time.monotonic() + 2
        key = (storage.remote, type(capture), capture.pk)
        identity = (type(capture), capture.pk)
        try:
            before = time.time_ns()
            # Count each directory once in the full pass. The same stat
            # supplies both upload and eviction decisions.
            # Every peer sees the same rows, but most directories exist on
            # just one node. A missing or skipped directory proves nothing
            # about the ctime of files that may later move here.
            if upload_capture(
                capture,
                storage,
                0 if since is None else verified.get(key, 0),
                candidates=candidates,
                automatic=True,
                retry_since=since if identity in retry else None,
                progress=(job, progress),
            ):
                # Rechecking a recovered path during discovery must not
                # count it a second time. Reuse the worker's own watermark.
                if isinstance(capture, Snapshot) and key not in verified:
                    progress["done"] += 1
                verified[key] = before
            else:
                verified.pop(key, None)
            retry.discard(identity)
        except UploadBusy:
            retry.add(identity)
            # Leave the watermark alone so late files on this node are retried.
            continue
        except Exception as error:
            # Continue the rest of this page, but never report a failed
            # transfer as a successful worker exit.
            job.exit_code = 1
            # A regenerated index or an earlier worker's output can differ
            # from the sealed copy. Retain both and recheck on a change or
            # full pass. An unrelated seal cannot resolve that collision.
            if isinstance(error, FileExistsError) and (
                isinstance(capture, Crawl)
                or Path(str(error)).name == CONSTANTS.JSONL_INDEX_FILENAME
                or capture.process_set.filter(parent__isnull=False).order_by().values("machine_id").distinct().count() > 1
            ):
                retry.discard(identity)
                verified.pop(key, None)
            else:
                retry.add(identity)
            logger.exception("Upload failed for %s %s", type(capture).__name__, capture.pk)
        if not candidates:
            continue
        # Even a partial scan establishes a lower bound. Waiting for every
        # directory before reclaiming anything lets repeated deployments
        # indefinitely starve eviction on a large archive. Keep the oldest
        # eligible captures seen so far, after releasing the upload claim.
        candidate = candidates.pop()
        excess += candidate[2]
        if candidate[0] <= cutoff:
            heapq.heappush(oldest, candidate)
        while excess > 0 and oldest:
            _, pk, _, checkpoint, native_paths, aliases = heapq.heappop(oldest)
            if not resuming and time.monotonic() >= next_poll:
                started = incremental(started)
                next_poll = time.monotonic() + 2
            try:
                excess -= trim_snapshot(storage, pk, checkpoint, excess, cutoff, native_paths=native_paths, aliases=aliases)
            except Exception:
                logger.exception("Unable to reclaim local outputs for %s", pk)
    return started


def follow_personas(*, profiles=False):
    from django.db import close_old_connections
    from archivebox.storage.inputs import sync_personas

    # Snapshot reconciliation can spend minutes on a single capture. Peer
    # updates must be visible even while the transfer pools are saturated.
    previous = {}
    while True:
        try:
            close_old_connections()
            if profiles:
                from archivebox.storage.personas import sync_profiles

                sync_profiles()
            else:
                previous = sync_personas(previous, profiles=False)
        except Exception:
            logger.exception("Could not check persona updates")
        time.sleep(60 if profiles else 5)


def run(*, previews=False, catalog=False):
    from threading import Thread
    from archivebox.core.models import Snapshot
    from archivebox.misc.db import collection_read_only, listen_for_snapshot_seals
    from archivebox.storage.inputs import sync_sources
    from django.db import close_old_connections
    from django.conf import settings
    from archivebox.storage.backends import archive_storage
    from archivebox.storage.cleanup import drain_deletions, register_storage_worker

    if "archive_remote" not in settings.STORAGES:
        return
    # A worker may be launched independently of server/CLI startup.
    while collection_read_only():
        time.sleep(2)
    register_storage_worker()
    storage = archive_storage()
    if previews:
        if not settings.ARCHIVE_STORAGE_UPLOAD:
            return
        # One Process can hold one upload claim. A separate listener can
        # publish a newly sealed preview while an earlier snapshot is still
        # transferring. The ordinary scan remains authoritative after a
        # restart, missed notification, or conflict.
        with listen_for_snapshot_seals() as wait:
            while True:
                ids = wait(2)
                close_old_connections()
                # A peer's seal is delivered here too. Don't create a
                # preview job for an absent or already published tree.
                captures = (
                    row
                    for row in with_snapshot_paths(settled(Snapshot).filter(pk__in=ids))
                    if row.output_dir.is_dir() and not checkpoint_path(storage, row).exists()
                )
                counts = {"done": 0, "total": len(ids)}
                for job, capture, _ in queued_uploads(scan_uploads(captures, previews=True), previews=True):
                    try:
                        if upload_capture(capture, storage, previews=True, progress=(job, counts)):
                            counts["done"] += 1
                    except UploadBusy:
                        continue
                    except Exception:
                        job.exit_code = 1
                        logger.exception("Preview upload failed for Snapshot %s", capture.pk)

    # Remote-only captures never reach the local upload walk. Check their
    # catalog separately so a slow LIST cannot delay new seals or deletions.
    if catalog:
        from django.db import connections
        from .maintenance import reconcile_catalog

        while True:
            try:
                reconcile_catalog(storage)
            except Exception:
                logger.exception("Unable to check the storage catalog")
            finally:
                connections.close_all()
            time.sleep(timedelta(days=1).total_seconds())

    # In-memory timestamps avoid opening checkpoints for unchanged captures.
    verified = {}
    retry = set()
    since = None
    if settings.ARCHIVE_STORAGE_UPLOAD:
        Thread(target=follow_personas, name="persona-sync", daemon=True).start()
        # Keep large profile transfers independent of lightweight auth updates.
        Thread(target=follow_personas, kwargs={"profiles": True}, name="profile-sync", daemon=True).start()

    sources = None
    next_scan = 0
    # Subscribe before scanning so a commit during a slow PUT is not lost.
    with listen_for_snapshot_seals() as wait:
        while True:
            full = time.monotonic() >= next_scan
            close_old_connections()
            if collection_read_only():
                time.sleep(2)
                continue
            drain_deletions(storage)
            if settings.ARCHIVE_STORAGE_UPLOAD:
                if full:
                    # A first import may contain thousands of files. Let sealed
                    # captures and queued deletions continue while peers catch up.
                    if sources is None or sources.done():
                        previous = None
                        if sources is not None and (failure := sources.exception()):
                            logger.error("Could not mirror sources", exc_info=failure)
                        elif sources is not None:
                            previous = sources.result()
                        sources = _uploads.submit(sync_sources, previous)
                since = reconcile(
                    storage,
                    verified,
                    since=None if full else since,
                    retry=retry,
                    max_bytes=settings.ARCHIVE_STORAGE_CACHE_MAX_BYTES,
                    wait=wait,
                )
                if full:
                    next_scan = time.monotonic() + 180
            # The index timestamp can predate this scan even though the seal
            # just committed. Include those exact IDs alongside ordinary changes.
            retry.update((Snapshot, pk) for pk in wait(2))


if __name__ == "__main__":
    from archivebox.config.django import setup_django

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", nargs="?", choices=("snapshot", "crawl"))
    parser.add_argument("pk", nargs="?")
    parser.add_argument("--previews", action="store_true")
    parser.add_argument("--catalog", action="store_true")
    args = parser.parse_args()
    setup_django(check_db=True)
    if args.kind and args.pk:
        upload(args.kind, args.pk)
    elif args.kind or args.pk:
        parser.error("Provide both capture type and ID")
    else:
        run(previews=args.previews, catalog=args.catalog)
