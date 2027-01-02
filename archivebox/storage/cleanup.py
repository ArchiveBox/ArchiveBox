"""Commit storage cleanup requests with the deletion, never with a network call."""

import hashlib
import json
import logging
import os
import stat
from contextlib import contextmanager
from datetime import datetime, timedelta
from itertools import batched

from django.conf import settings
from django.core import signing
from django.db import transaction
from django.db.models.functions import Now
from django.utils import timezone

from .backends import valid_name
from .connection import delete_if_exists, is_missing
from archivebox.misc.db import require_writable, sqlite_immediate_transaction_mode

from .models import File

logger = logging.getLogger(__name__)
DELETED_AT = "DELETED_AT.txt"


def deletion_marker(when=None, request=None):
    """Only the first line is machine-readable. Never log raw argv, queries or credentials."""
    import socket
    import click
    from django.contrib.auth import get_user_model
    from archivebox.cli import get_cli_user
    from archivebox.core.middleware import current_request
    from archivebox.machine.models import Machine

    when = when or timezone.now()
    user = machine = None
    username = cmd = "unknown"
    api = "python"
    try:
        request = request or current_request.get()
        ctx = click.get_current_context(silent=True)
        if request:
            user = request.user
            api = "mcp" if request.path == "/api/v1/mcp" else "rest" if request.path.startswith("/api/") else "admin"
            cmd = f"{request.method} {request.path}"
        elif ctx and (ctx.info_name in ("remove", "delete") or get_cli_user()):
            user = get_cli_user()
            api = "mcp" if ctx.find_object(get_user_model()) else "cli"
            cmd = ctx.command_path
            if ctx.params.get("yes"):
                cmd += " --yes"
            if api == "cli":
                username = ctx.meta.get("archivebox.username", "system")
                if username != "system":
                    cmd += f" --user={username}"
                if user is None:
                    user = get_user_model().objects.filter(username=username).only("pk", "username").first()
        machine = Machine.current_readonly(fields=("pk", "hostname"))
    except Exception:
        # Diagnostic attribution must never prevent a deletion.
        logger.debug("Could not identify deletion caller", exc_info=True)

    def field(value):
        return " ".join(str(value or "unknown").split())[:256]

    return (
        f"{when.isoformat()}\n"
        f"user: id={field(getattr(user, 'pk', None))} username={field(getattr(user, 'username', username))}\n"
        f"machine: id={machine.pk.hex if machine else 'unknown'} hostname={field(machine.hostname if machine else socket.gethostname())}\n"
        f"method: api={api} cmd={json.dumps(field(cmd), ensure_ascii=False)}\n"
    )


def read_deletion_marker(directory, remote, *, limit=100):
    """Read a bounded prefix. Only the original UTC timestamp directs cleanup."""
    from archivebox.config.constants import CONSTANTS

    marker = directory / DELETED_AT
    key = marker.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    try:
        if remote and hasattr(remote, "open_range"):
            source = remote.open_range(key, 0, limit)
        else:
            source = remote.open(key, "rb") if remote else marker.open("rb")
        with source:
            data = source.read(limit)
    except Exception as exc:
        # Some providers fetch on the first read. A peer can collect the
        # file at either step. Other I/O failures must keep the job queued.
        if is_missing(exc, remote, key):
            return None
        if remote and not isinstance(exc, OSError):
            raise OSError(f"Could not read {key}") from exc
        raise
    first = data.split(b"\n", 1)[0]
    if len(first) >= 100:
        return None
    try:
        when = datetime.fromisoformat(first.decode("ascii").strip())
    except ValueError:
        return None
    if not timezone.is_aware(when) or when > timezone.now():
        return None
    return when, data.decode("utf-8", errors="replace").replace("\x00", "")


def write_deletion_marker(directory, text):
    from django.core.files.base import ContentFile
    from archivebox.config.constants import CONSTANTS
    from .backends import archive_storage

    if not transaction.get_autocommit():
        raise RuntimeError("Snapshot filesystem deletion must run outside a database transaction")
    key = (directory / DELETED_AT).relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    if not valid_name(key):
        raise ValueError("Invalid snapshot path")
    remote = archive_storage().remote
    if remote:
        if not remote.exists(key):
            require_writable()
            try:
                saved = remote.save(key, ContentFile(text.encode()))
            except FileExistsError:
                if not remote.exists(key):
                    raise
            else:
                # Another node may have won the create since exists(). Django
                # can give the losing write a unique name. Remove only our
                # extra copy, never overwrite or retime the original.
                if saved != key:
                    if not remote.exists(key):
                        raise FileExistsError(key)
                    delete_if_exists(remote, saved)
        return
    if directory.resolve() != CONSTANTS.ARCHIVE_DIR.resolve() / directory.relative_to(CONSTANTS.ARCHIVE_DIR):
        raise ValueError("Snapshot deletion traverses a symlink")
    directory.mkdir(parents=True, exist_ok=True)
    try:
        with (directory / DELETED_AT).open("x", encoding="utf-8") as marker:
            marker.write(text)
    except FileExistsError:
        pass  # Retrying a deletion never restarts the retention period.


def destination():
    # Job signatures are readable. Never serialize a connection URL or
    # credentials into the queue, even for providers without a bucket name.
    if "archive_remote" not in settings.STORAGES:
        from archivebox.config.constants import CONSTANTS

        return hashlib.sha256(str(CONSTANTS.ARCHIVE_DIR).encode()).hexdigest()
    config = settings.STORAGES["archive_remote"]
    options = config.get("OPTIONS", {})
    target = {
        k: v
        for k, v in options.items()
        if k not in {"access_key", "secret_key", "account_key", "client_config", "credentials", "app_secret"}
    }
    if "params" in target:
        target["params"] = {k: v for k, v in target["params"].items() if k != "password"}
    return hashlib.sha256(json.dumps([config["BACKEND"], target], sort_keys=True, default=str).encode()).hexdigest()


def register_storage_worker():
    from archivebox.machine.models import Machine

    # A Machine row can come from an imported archive or a one-off CLI.
    # Only servers that actually ran storage for this destination participate.
    # Last-seen timestamps would silently drop an offline server's cleanup.
    machine = Machine.current()
    target = destination()
    with sqlite_immediate_transaction_mode("default"), transaction.atomic():
        row = Machine.objects.select_for_update().get(pk=machine.pk)
        if row.config.get("_ARCHIVE_STORAGE_WORKER") != target:
            Machine.objects.filter(pk=row.pk).update(config={**row.config, "_ARCHIVE_STORAGE_WORKER": target})


def cleanup_command(worker_type, capture, plugin, names, *, target=None, marker=None):
    # Bind delayed jobs to their original destination, even after a restore.
    payload = [target or destination(), capture._meta.label_lower, str(capture.pk), plugin, names]
    if marker:
        # Bind the original request time to the same signed job as its keys.
        payload.append(marker)
    return [signing.dumps(payload, salt=worker_type, compress=True)]


def queue_persona_deletion(sender, instance, using, **kwargs):
    from archivebox.machine.models import Machine, Process

    # Django clears instance.pk before an outer admin transaction commits.
    # Capture identity only. Resolving persona.path would already read disk.
    pk, name = instance.pk.hex, instance.name
    from archivebox.workers.filesystem_background_jobs import pending_account_deletion

    parent_id = None if instance.created_by.is_active else pending_account_deletion(instance.created_by_id, using)
    local = Machine.current_readonly(fields=("pk",))
    workers = Machine.objects.using(using).filter(config__has_key="_ARCHIVE_STORAGE_WORKER")
    peers = dict(workers.values_list("pk", "config___ARCHIVE_STORAGE_WORKER"))
    targets = set(peers.values())
    if "archive_remote" in settings.STORAGES:
        targets.add(destination())

    remote = [cleanup_command("storage-delete", instance, "", [], target=target) for target in targets if target]

    def enqueue(machine):
        jobs = [Process.filesystem_background_job("storage-delete", cmd, machine_id=machine.pk, parent_id=parent_id) for cmd in remote]
        # A peer may have been offline since its last profile download. Its
        # local cleanup is independent of the currently configured bucket.
        for peer in set(peers) | {machine.pk}:
            kind = "persona-delete-local"
            cmd = signing.dumps([str(peer), pk, name], salt=kind)
            jobs.append(
                Process.filesystem_background_job(kind, [cmd], machine_id=peer, parent_id=parent_id if peer == machine.pk else None),
            )
        Process.objects.using(using).bulk_create(jobs)
        # Local-only installations may have no storage worker. Try this
        # machine after commit and leave failed removals for the runner.
        transaction.on_commit(drain_persona_deletions, using=using, robust=True)

    if local is None:
        # Only the first-ever registration probes the host and writes config.
        transaction.on_commit(lambda: enqueue(Machine.current()), using=using)
    else:
        enqueue(local)


def pending_persona_deletions(*, due=True, include_storage=False):
    from archivebox.machine.models import Machine, Process

    kinds = ["persona-delete-local"]
    if include_storage and "archive_remote" not in settings.STORAGES:
        kinds.append("storage-delete-local")
    if due:
        Machine.current()
    pending = Process.objects.filesystem_background_jobs(kinds, statuses=("queued",))
    return pending.filter(retry_at__lte=Now()) if due else pending


def deleting_persona_names():
    # Block reuse of stale cookies while a returning peer still has work
    # queued, including jobs currently claimed or waiting for retry.
    return {
        signing.loads(cmd[0], salt="persona-delete-local")[2].casefold()
        for cmd in pending_persona_deletions(due=False).values_list("cmd", flat=True)
    }


def drain_persona_deletions():
    from archivebox.workers.filesystem_background_jobs import filesystem_background_jobs

    for job in pending_persona_deletions().order_by("retry_at")[:50]:
        try:
            peer, pk, name = signing.loads(job.cmd[0], salt=job.worker_type)
            if peer != str(job.machine_id):
                raise ValueError("Persona deletion belongs to another machine")
            with storage_claim(job) as lost:
                if lost is not None:
                    filesystem_background_jobs()[job.worker_type]["run"](pk, name, lost)
        except Exception:
            logger.exception("Local persona deletion %s remains queued", job.pk)


def queue_peer_cleanup(capture, *, plugin="", replaced=None, using="default"):
    from archivebox.config.constants import CONSTANTS
    from archivebox.machine.models import Machine, Process

    # Offline workers drain their own queue when they return. The writer
    # already owns the new bytes or has handled its own local deletion.
    local = Machine.current_readonly(fields=("pk",))
    peers = list(
        Machine.objects.using(using)
        .filter(config___ARCHIVE_STORAGE_WORKER=destination())
        .exclude(pk=local.pk if local else None)
        .values_list("pk", flat=True),
    )
    if not peers:
        return
    if replaced is None:
        paths = (root / plugin for root in capture.storage_path_candidates()) if plugin else capture.output_dir_candidates
        names = [path.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix() for path in paths]
        kind = "storage-delete-local"
    else:
        names = replaced
        kind = "storage-refresh"
    cmd = cleanup_command(kind, capture, plugin, names)
    Process.objects.using(using).bulk_create(
        [Process.filesystem_background_job(kind, cmd, machine_id=peer) for peer in peers],
    )


def delete_snapshot_files(snapshot, using, marker=None):
    """Drain a durable snapshot deletion before Django collects its children."""
    from archivebox.machine.models import Machine

    if "archive_remote" in settings.STORAGES:
        # The snapshot is already marked for deletion. Publish all keys
        # before dropping their only catalog record, even on a fresh CLI.
        queue_remote_deletion(snapshot, using, machine=Machine.current(), marker=marker)

    # Global Django delete receivers cause the collector to instantiate and
    # signal every File in a single transaction. Limit each collector instead.
    rows = File.objects.using(using).filter(snapshot=snapshot)
    removed = 0
    while ids := list(rows.values_list("pk", flat=True)[:500]):
        with sqlite_immediate_transaction_mode(using):
            count, _ = rows.filter(pk__in=ids).delete()
        removed += count
    return removed


def plugin_in_use(snapshot, plugin, using):
    from .inventory import manifest_files

    results = snapshot.archiveresult_set.using(using)
    if results.filter(plugin=plugin).exists():
        return True
    # Other plugins can refer to this directory by a root-relative path.
    # Only decode candidate reports for this snapshot, even before backfill.
    references = results.filter(output_files__icontains="root_relative").values_list("pk", "plugin", "output_files")
    for report in references.iterator(chunk_size=16):
        if any(name.startswith(plugin + "/") for name in manifest_files([report])):
            return True
    return False


def queue_deletion(sender, instance, using, origin, **kwargs):
    if "archive_remote" not in settings.STORAGES:
        return
    from archivebox.core.models import ArchiveResult, Snapshot

    plugin = ""
    capture = instance
    if sender is ArchiveResult:
        # Cascades already have a snapshot job. Use post_delete for a queryset
        # deletion so all hooks in this batch have disappeared before testing.
        if not isinstance(origin, ArchiveResult) and getattr(origin, "model", None) is not ArchiveResult:
            return
        capture = instance.snapshot
        plugin = instance.plugin
        if not valid_name(plugin) or "/" in plugin or plugin_in_use(capture, plugin, using):
            return

    queue_peer_cleanup(capture, plugin=plugin, using=using)
    if sender is Snapshot and getattr(instance, "_output_files_deleted", False):
        return  # Direct deletion already queued the manifest and catalog.
    queue_remote_deletion(capture, using, result=instance if plugin else None)


def queue_remote_deletion(capture, using, *, result=None, machine=None, marker=None):
    from archivebox.config.constants import CONSTANTS
    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.machine.models import Machine, Process

    plugin = result.plugin if result else ""
    roots = capture.storage_path_candidates() if isinstance(capture, Snapshot) else capture.output_dir_candidates
    prefixes = tuple(root.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix() + "/" for root in roots)
    if plugin:
        prefixes = tuple(f"{prefix}{plugin}/" for prefix in prefixes)

    # Machine.current() can probe hardware and reconcile ArchiveBox.conf.
    # Delete signals run inside the collector transaction, so use SQL only.
    machine = machine or Machine.current_readonly(fields=("pk",))
    jobs = Process.objects.using(using)

    if isinstance(capture, Snapshot) and not plugin and not marker:
        marker = deletion_marker()

    from archivebox.workers.filesystem_background_jobs import pending_account_deletion

    owner = (capture.owner if isinstance(capture, Snapshot) else None) or capture.created_by
    parent_id = None if plugin or owner.is_active else pending_account_deletion(owner.pk, using)

    def enqueue(batches):
        commands = [cleanup_command("storage-delete", capture, plugin, names, marker=marker) for names in batches]
        if not commands:
            return

        def save_jobs():
            owner = machine or Machine.current()
            jobs.bulk_create(
                [Process.filesystem_background_job("storage-delete", cmd, machine_id=owner.pk, parent_id=parent_id) for cmd in commands],
            )

        if machine:
            save_jobs()
        else:
            # An unregistered CLI host has no Process.machine FK yet. Only
            # this first registration needs to wait for the collector to exit.
            transaction.on_commit(save_jobs, using=using)

    if not isinstance(capture, Snapshot):
        # Crawl files have no snapshot FK. Only these UUID directories are
        # owned by this crawl, never a parent domain or another snapshot.
        enqueue([prefixes])
        return
    from .inventory import manifest_files

    rows = File.objects.using(using).filter(snapshot=capture)
    entries = {key: pk for pk, key in rows.values_list("pk", "path") if key.startswith(prefixes) and valid_name(key)}
    # A deletion can precede or interrupt the explicit backfill. Recover
    # declared keys from SQL only, without scanning or deleting unknown files.
    results = (
        [(result.pk, plugin, result.output_files)]
        if result is not None
        else ArchiveResult.objects.using(using).filter(snapshot=capture).values_list("pk", "plugin", "output_files")
    )
    for name in manifest_files(results):
        if plugin and not name.startswith(plugin + "/"):
            continue
        for root in roots:
            key = (root / name).relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
            if valid_name(key):
                entries.setdefault(key, None)
    # A peer may have published a manifest while our catalog was still
    # empty. Publish only the marker here. The scanner queues any leftovers
    # after it has verified that the marker and the objects coexist.
    if not plugin and not entries and roots[0].name == capture.pk.hex:
        entries[prefixes[0] + DELETED_AT] = None
    enqueue(batched(entries, 500))
    if plugin:
        for batch in batched((pk for pk in entries.values() if pk is not None), 500):
            rows.filter(pk__in=batch).delete()


@contextmanager
def storage_claim(job):
    from django_abx_model_workers.claims import renew_process_claim
    from archivebox.misc.db import collection_read_only
    from archivebox.machine.models import Process
    from archivebox.workers.models import ACTIVE_STATE_LEASE_SECONDS

    # One job may contain hundreds of remote keys. The next worker must not
    # claim a slow batch just because the first minute elapsed. A crashed
    # owner's heartbeat stops and leaves its queue entry available for retry.
    started = timezone.now()
    lease = Now() + timedelta(seconds=ACTIVE_STATE_LEASE_SECONDS)
    # Compare the previous claim token, written by Django. SQLite's Now()
    # stores milliseconds, so comparing modified_at against a Python datetime
    # with six fractional digits can strand failed jobs after lease expiry.
    pending = Process.objects.filter(pk=job.pk, status="queued", started_at=job.started_at, retry_at__lte=Now())
    # A reclaimed page starts at the beginning. Clear the previous
    # worker's count in the same write that replaces its claim.
    job.stdout = ""
    if not pending.update(started_at=started, modified_at=Now(), retry_at=lease, stdout=job.stdout):
        yield None
        return
    owner = Process.objects.filter(pk=job.pk, status="queued", started_at=started)
    with renew_process_claim(owner, read_only=collection_read_only, name=f"{job.worker_type}-heartbeat", process=job) as lost:
        yield lost
        if not lost.is_set():
            owner.filter(retry_at__gt=Now()).update(
                status="exited",
                exit_code=job.exit_code or 0,
                stdout="",
                ended_at=Now(),
                retry_at=None,
                modified_at=Now(),
            )


def drain_deletions(storage, *, local_only=False):
    drain_persona_deletions()
    if local_only and "archive_remote" in settings.STORAGES:
        return
    from archivebox.machine.models import Machine, Process
    from .workers import active_upload
    from archivebox.core.models import Snapshot

    from archivebox.workers.filesystem_background_jobs import filesystem_background_jobs

    # Keep local cache removal pinned to its origin. Signed remote deletes
    # can be drained by a peer after validating the storage destination.
    Machine.current()
    kinds = ["storage-delete-local"]
    if storage.remote is not None:
        kinds.extend(["storage-delete", "storage-refresh"])
    pending = (
        Process.objects.filesystem_background_jobs(kinds, statuses=("queued",), include_shared=True)
        .filter(retry_at__lte=Now())
        .order_by("retry_at")
    )
    for job in list(pending[:50]):
        try:
            target, model, pk, plugin, names, *details = signing.loads(job.cmd[0], salt=job.worker_type)
            if target != destination():
                job.safe_update({"retry_at": Now() + timedelta(seconds=10)}, refresh=False)
                continue
            # A direct deletion can still be committing catalog pages.
            # Keep the job queued until the parent row has gone.
            deleting = model == "core.snapshot" and Snapshot.objects.filter(pk=pk, status=Snapshot.DELETING_STATE).exists()
            if deleting or active_upload(f"{model}:{pk}", all_machines=True):
                # Move busy captures behind other due jobs. The next poll can
                # pick them up immediately after the upload releases its claim.
                job.safe_update({"retry_at": Now()}, refresh=False)
                continue
            with storage_claim(job) as lost:
                if lost is not None:
                    filesystem_background_jobs()[job.worker_type]["run"](model, pk, plugin, names, job, lost, storage, *details)
        except Exception:
            logger.exception("Storage deletion %s remains queued", job.pk)


def has_marked_outputs(directory, remote):
    # A late sync can restore a subtree without its manifest. Discovery and
    # the worker must agree on emptiness without listing the entire capture.
    from archivebox.config.constants import CONSTANTS
    from .connection import object_page

    if remote is None:
        with os.scandir(directory) as entries:
            return any(entry.name != DELETED_AT for entry in entries)
    prefix = directory.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix() + "/"
    page = object_page(remote, prefix, None, limit=3, recursive=False)
    if page is not None:
        entries, token = page
        return bool(token) or any(name not in (prefix + DELETED_AT, prefix) for name, _, _ in entries)
    children, files = remote.listdir(prefix)
    return bool(children or set(files) - {DELETED_AT})


def queue_marked_deletion(directory, marker, remote, *, expired=False):
    from archivebox.config.constants import CONSTANTS
    from archivebox.core.models import Snapshot
    from archivebox.core.rescan import rescan_paths
    from archivebox.machine.models import Machine, Process
    from .maintenance import pending_deletions

    # No Snapshot row survives the original delete. Sign the exact marker
    # and canonical directory instead of reconstructing a row from stale data.
    name = directory.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    kind = "storage-delete" if remote else "storage-delete-local"
    machine = Machine.current_readonly(fields=("pk",)) or Machine.current()
    if directory.parent == CONSTANTS.USERS_DIR:
        from django.contrib.auth import get_user_model

        if not expired:
            raise ValueError("Account cleanup requires an expired marker")
        capture = get_user_model()(username=directory.name)
    else:
        rescan_paths([name])
        capture = Snapshot(id=directory.name)
    # The signed marker timestamp authorizes removing only this marker.
    # Leftover files instead require a missing Snapshot and a matching marker.
    cmd = cleanup_command(kind, capture, "", {name: marker}, marker=marker if expired else None)
    with transaction.atomic():
        if expired:
            if Process.objects.filesystem_background_jobs([kind], statuses=("queued",), include_shared=True).filter(cmd=cmd).exists():
                return
        elif directory.name in pending_deletions({directory.name}) or Snapshot.objects.filter(pk=directory.name).exists():
            return
        Process.filesystem_background_job(kind, cmd, machine_id=machine.pk).save(force_insert=True)


def delete_outputs(model, pk, plugin, names, job, lost, storage, marker_text=None):
    from django.apps import apps
    from archivebox.config.constants import CONSTANTS
    from .maintenance import remote_files

    if isinstance(names, dict) and marker_text:
        from archivebox.core.rescan import MARKER_RETENTION, rescan_paths

        (name,) = names
        if not valid_name(name):
            raise ValueError("Invalid deletion marker path")
        directory = CONSTANTS.ARCHIVE_DIR / name
        if directory.parent != CONSTANTS.USERS_DIR:
            rescan_paths([name])
        if not storage.remote and (directory.resolve() != directory or (directory / DELETED_AT).is_symlink()):
            return
        # Listings and even the original owner may have changed while
        # queued. A replacement marker starts its own retention period.
        result = read_deletion_marker(directory, storage.remote)
        if not result or result[1].split("\n", 1)[0] != marker_text or result[0] + timedelta(seconds=MARKER_RETENTION) > timezone.now():
            return
        # Reusing a username leaves the new user's files intact. Snapshot
        # markers must stay until a worker has collected all late writes.
        if directory.parent != CONSTANTS.USERS_DIR and has_marked_outputs(directory, storage.remote):
            return
        if not lost.is_set():
            require_writable()
            delete_if_exists(storage.remote or storage, name + "/" + DELETED_AT)
            if not storage.remote:
                from contextlib import suppress

                with suppress(OSError):
                    directory.rmdir()
        return
    capture = apps.get_model(model)
    if model == "core.snapshot" and isinstance(names, dict):
        from .connection import delete_marked_outputs

        if not transaction.get_autocommit():
            raise RuntimeError("Snapshot filesystem deletion must run outside a database transaction")
        ((root, expected),) = names.items()
        marker = root + "/" + DELETED_AT
        backend = storage.remote or storage
        if root.split("/")[-1] != pk:
            return
        # A delayed worker must never recreate a missing marker, extend its
        # lifetime, or apply an earlier deletion to a replacement snapshot.
        result = read_deletion_marker(CONSTANTS.ARCHIVE_DIR / root, storage.remote)
        if not result or result[1].split("\n", 1)[0] != expected.split("\n", 1)[0]:
            return
        if not lost.is_set() and not capture.objects.filter(pk=pk).exists():
            require_writable()
            delete_marked_outputs(backend, root, marker, lost)
        return

    paths = {}
    local = job.worker_type != "storage-delete"
    refresh = job.worker_type == "storage-refresh"
    if local:
        # Pin the entries for this attempt only. A rescan can import
        # a directory while this job is waiting for the database.
        root = CONSTANTS.ARCHIVE_DIR.resolve()
        for name in names:
            path = root / name
            if not valid_name(name) or path.parent.resolve() != path.parent:
                raise ValueError("Unsafe archive deletion path")
            try:
                info = path.lstat()
                # A delayed refresh may only drop older, individual files.
                # Never remove a directory or a later local capture.
                if refresh and (not stat.S_ISREG(info.st_mode) or info.st_mtime >= job.created_at.timestamp()):
                    continue
                paths[path] = info
            except FileNotFoundError:
                continue
    # Recheck after filesystem lookups, immediately before removal.
    if plugin:
        live = capture.objects.filter(pk=pk).first()
        if live is None or plugin_in_use(live, plugin, live._state.db):
            return
    elif not refresh and capture.objects.filter(pk=pk).exists():
        return
    if model == "personas.persona":
        from .personas import delete_remote_persona

        delete_remote_persona(storage.remote, pk, lost)
    elif local:
        for path, original in paths.items():
            try:
                current = path.lstat()
            except FileNotFoundError:
                continue
            if not os.path.samestat(original, current):
                raise OSError(f"Output changed during deletion: {path}")
            if lost.is_set():
                return
            require_writable()
            capture.delete_output_paths((path,))
    else:
        if model == "core.snapshot" and not plugin:
            from django.db import connection
            from pathlib import PurePosixPath

            if not connection.get_autocommit():
                raise RuntimeError("Snapshot filesystem deletion must run outside a database transaction")

            # A signed job can span several batches. Publish the intent before
            # removing any objects and leave it for peers with stale listings.
            # Never create a marker for plugin cleanup or a legacy alias.
            roots = {PurePosixPath(*name.split("/")[:6]) for name in names}
            markers = set()
            for root in roots:
                if len(root.parts) != 6 or root.parts[2] != CONSTANTS.SNAPSHOTS_DIR_NAME or root.name != pk.replace("-", ""):
                    continue
                marker = str(root / DELETED_AT)
                markers.add(marker)
                if lost.is_set():
                    return
                text = marker_text or deletion_marker(job.created_at)
                write_deletion_marker(CONSTANTS.ARCHIVE_DIR / root, text)
            names = [name for name in names if name not in markers]
        if model == "crawls.crawl":
            names = [key for prefix in names for key, _ in remote_files(storage.remote, prefix, sizes=False)]
        for name in names:
            if lost.is_set():
                return
            delete_if_exists(storage.remote, name)
