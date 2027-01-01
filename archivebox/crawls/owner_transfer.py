"""Prepare inactive Crawl storage for an ownership transfer without changing its rows."""

import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import stat
from tempfile import TemporaryDirectory
from uuid import UUID

from django.core.exceptions import ValidationError


def _moved_path(path: Path, paths: dict[Path, Path]) -> Path | None:
    for before in (path, *path.parents):
        if (after := paths.get(before)) is not None:
            return after / path.relative_to(before)
    # Another machine can mount the same collection at a different path.
    # Match the complete archive-relative root, never just the owner name.
    from archivebox.config import CONSTANTS

    for before in path.parents:
        if before.parent.name == CONSTANTS.USERS_DIR.name and before.parent.parent.name == CONSTANTS.ARCHIVE_DIR.name:
            relative = path.relative_to(before.parent)
            local = CONSTANTS.USERS_DIR / relative
            for root in (local, *local.parents):
                if (target := paths.get(root)) is not None:
                    return target / local.relative_to(root)
    return None


def _copy_directory(
    source_fd: int,
    original: Path,
    prepared: Path,
    paths: dict[Path, Path],
    crawl_links: dict[Path, Path],
) -> None:
    from archivebox.core.collection_dedupe import permitted_shared_file

    root = next(root for root in paths if original.is_relative_to(root))
    final_directory = _moved_path(original, paths)
    if final_directory is None:
        raise ValidationError("The source directory is not in the ownership transfer.")
    with os.scandir(source_fd) as entries:
        for entry in entries:
            source = original / entry.name
            target = prepared / entry.name
            mode = entry.stat(follow_symlinks=False).st_mode
            if stat.S_ISDIR(mode):
                child_fd = os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=source_fd)
                try:
                    target.mkdir()
                    _copy_directory(child_fd, source, target, paths, crawl_links)
                finally:
                    os.close(child_fd)
            elif stat.S_ISREG(mode):
                flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
                with os.fdopen(os.open(entry.name, flags, dir_fd=source_fd), "rb") as src, target.open("xb") as dst:
                    actual = os.fstat(src.fileno())
                    if not stat.S_ISREG(actual.st_mode):
                        raise ValidationError("Only regular files and archive links can be transferred.")
                    shutil.copyfileobj(src, dst)
                    os.fchmod(dst.fileno(), stat.S_IMODE(actual.st_mode) & 0o777)
            elif stat.S_ISLNK(mode):
                link = os.readlink(entry.name, dir_fd=source_fd)
                old_target = Path(os.path.abspath(source.parent / link))
                new_target = _moved_path(old_target, paths)
                if new_target is None:
                    # A transfer cannot preserve the link by copying material
                    # from a capture that was not part of the operation.
                    raise ValidationError("The archive link points outside the files being transferred.")
                target_root = next(root for root, moved in paths.items() if new_target.is_relative_to(moved))
                if root != target_root and crawl_links.get(source) != old_target:
                    # A snapshot can share a retained file only under the existing
                    # same-owner/visibility rule, not merely a matching path.
                    if not permitted_shared_file(root, source, old_target.resolve()):
                        raise ValidationError("This archive link cannot be preserved when transferring ownership.")
                target.symlink_to(os.path.relpath(new_target, final_directory))
            else:
                raise ValidationError("Only regular files and archive links can be transferred.")


def _rewrite_index(
    index: Path,
    crawl_id: UUID,
    owner_id: int,
    username: str,
    paths: dict[Path, Path],
    replacement_crawl=None,
) -> dict | None:
    if index.is_symlink():
        raise ValidationError("Archive index.jsonl must be a regular file.")
    if not index.is_file():
        return None
    original = index.read_bytes()
    edited = []
    for line in io.BytesIO(original):
        try:
            obj = json.loads(line)
        except (ValueError, UnicodeError):
            edited.append(line)
            continue
        if not isinstance(obj, dict):
            edited.append(line)
            continue
        changed = False
        if obj.get("type") == "Crawl" and str(obj.get("id", "")).replace("-", "") == crawl_id.hex:
            if replacement_crawl:
                obj = replacement_crawl.to_json()
            else:
                obj.update(created_by=username, created_by_id=owner_id)
            changed = True
        elif obj.get("type") == "Snapshot" and str(obj.get("crawl_id", "")).replace("-", "") == crawl_id.hex:
            obj.update(created_by_username=username, created_by_id=owner_id)
            if replacement_crawl:
                obj.update(crawl_id=str(replacement_crawl.pk), persona_id=None, persona_name=None)
            changed = True
        elif obj.get("type") in {"ArchiveResult", "Process"} and isinstance(pwd := obj.get("pwd"), str):
            old_pwd = Path(pwd)
            new_pwd = _moved_path(old_pwd, paths) if old_pwd.is_absolute() else None
            if new_pwd is not None:
                obj["pwd"] = str(new_pwd)
                changed = True
        edited.append((json.dumps(obj).encode("utf-8") + (b"\n" if line.endswith(b"\n") else b"")) if changed else line)
    contents = b"".join(edited)
    if contents == original:
        return None
    # Replace only the prepared metadata file, not the capture's original,
    # since its per-file digest remains the audit anchor.
    replacement = index.with_name(".owner-transfer-index.jsonl")
    with replacement.open("xb") as out:
        out.write(contents)
    replacement.chmod(stat.S_IMODE(index.stat().st_mode))
    replacement.replace(index)
    return {
        "path": index.name,
        "before_sha256": hashlib.sha256(original).hexdigest(),
        "after_sha256": hashlib.sha256(contents).hexdigest(),
    }


def _move_record(operation_id, source, after, changed):
    from archivebox.config import CONSTANTS

    event = {
        "operation_id": operation_id.hex,
        "before": source.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix(),
        "after": after.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix(),
        "changed_files": [changed] if changed else [],
    }
    return json.dumps(event).encode("utf-8") + b"\n"


def prepare_crawl_owner_transfer(
    crawl,
    new_owner,
    destination: Path,
    *,
    operation_id: UUID,
    process_id,
    counts,
    remote,
    snapshot=None,
    replacement_crawl=None,
):
    """Copy the authorized set for one Crawl into an isolated empty directory.

    The caller must hold the Crawl lifecycle lock and protect the source from
    other mutations. Do not publish the destination or change DB ownership here.
    """
    from archivebox.config import CONSTANTS
    from archivebox.core.models import Snapshot
    from django_compact_uuid import compact_uuid
    from archivebox.workers.filesystem_background_jobs import job_queue

    destination = destination.resolve(strict=True)
    archive_dir = CONSTANTS.ARCHIVE_DIR.resolve()
    # The temporary tree lives on the destination mount, as with filesystem
    # migration, but outside every viewable Crawl and Snapshot directory.
    if destination.parent != archive_dir or not destination.name.startswith(".crawl-transfer-") or any(destination.iterdir()):
        raise ValidationError("Ownership transfer preparation needs a private empty directory on the archive filesystem.")
    if new_owner.pk == crawl.created_by_id:
        raise ValidationError("The Crawl already belongs to this user.")
    if snapshot is None and (crawl.persona_id or crawl.schedule_id or crawl.crawlschedule_set.exists()):
        raise ValidationError("Transfer the Crawl's linked persona or schedule separately.")
    snapshots = [snapshot] if snapshot else list(crawl.snapshot_set.order_by("pk"))
    for item in snapshots:
        # The lifecycle claim excludes active captures. Queued and paused
        # work can resume at the new path, but deletion owns its own files.
        if item.status == Snapshot.DELETING_STATE:
            raise ValidationError("Finish deleting snapshots before transferring this crawl.")
        if item.fs_version != item.filesystem.current:
            raise ValidationError("This transfer requires current-layout snapshots.")
        if item.owner_id and item.owner_id != new_owner.pk:
            raise ValidationError("A snapshot belongs to another owner.")

    old_account = CONSTANTS.USERS_DIR / crawl.created_by.username
    new_account = CONSTANTS.USERS_DIR / new_owner.username
    if old_account.resolve() != old_account or new_account.resolve() != new_account:
        raise ValidationError("Archive account paths must not contain symlinks.")
    current, historical = crawl.output_dir_candidates
    if snapshot is None and os.path.lexists(historical):
        raise ValidationError("Move historical Crawl output to its compact directory before transferring ownership.")
    crawl_links = {
        current
        / CONSTANTS.SNAPSHOTS_DIR_NAME
        / Snapshot.extract_domain_from_url(snapshot.url)
        / compact_uuid(snapshot.pk).hex: snapshot.output_dir
        for snapshot in snapshots
    }
    sources = [item.output_dir for item in snapshots]
    if snapshot is None:
        sources.append(current)
    paths = {source: new_account / source.relative_to(old_account) for source in sources}
    if any(os.path.lexists(path) for path in paths.values()):
        raise ValidationError("A destination Crawl or Snapshot already exists.")

    # A snapshot can have both a local and a remote copy. Count it only
    # after its last storage pass. The crawl's own files add no snapshots.
    counts["total"] = len(snapshots)
    prepared = {}
    histories = {}
    for source, after in paths.items():
        if source.resolve() != source or after.resolve() != after:
            raise ValidationError("Crawl and Snapshot paths must not contain symlinks.")
        if not source.exists():
            continue
        job_queue.report(process_id, counts, detail=new_owner.get_username())
        work = destination / str(len(prepared))
        work.mkdir()
        fd = os.open(source, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            _copy_directory(fd, source, work, paths, crawl_links)
        finally:
            os.close(fd)
        changed = _rewrite_index(
            work / CONSTANTS.JSONL_INDEX_FILENAME,
            UUID(str(crawl.pk)),
            new_owner.pk,
            new_owner.username,
            paths,
            replacement_crawl,
        )
        log = work / "moves.jsonl"
        hashes_dir = work / "hashes"
        if not (work / "hashes.json").is_file() and not hashes_dir.is_symlink() and (hashes_dir / "hashes.json").is_file():
            log = hashes_dir / "moves.jsonl"
        with os.fdopen(os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600), "ab") as log_file:
            log_file.write(_move_record(operation_id, source, after, changed))
        histories[after] = (log.relative_to(work).as_posix(), log)
        prepared[work] = after
        if not remote and source != current:
            counts["done"] += 1
    return prepared, paths, snapshots, histories


def _crawl_revision(crawl, snapshot_id=None) -> list:
    snapshots = crawl.snapshot_set.filter(pk=snapshot_id) if snapshot_id else crawl.snapshot_set.all()
    rows = snapshots.order_by("pk").values_list("pk", "modified_at", "status", "retry_at", "fs_version", "owner_id")
    return [
        crawl.modified_at.isoformat(),
        crawl.status,
        crawl.retry_at.isoformat() if crawl.retry_at else None,
        [
            [str(pk), modified_at.isoformat(), status, retry_at.isoformat() if retry_at else None, fs_version, owner_id]
            for pk, modified_at, status, retry_at, fs_version, owner_id in rows
        ],
    ]


def transfer_inactive_crawl_owner(
    crawl_id: UUID,
    owner_id: int,
    *,
    expected_owner_id: int | None = None,
    snapshot_id: UUID | None = None,
    process_id: UUID | None = None,
) -> None:
    """Move one inactive Crawl from an explicit collection maintenance worker."""
    from uuid import uuid4, uuid5
    from django.db.models import Q, TextField, Value
    from django.db.models.functions import Concat, Substr
    from archivebox.core.models import Snapshot
    from archivebox.storage.models import File
    from archivebox.storage.backends import archive_storage
    from archivebox.storage.connection import delete_if_exists
    from archivebox.storage.move import move_snapshot
    from archivebox.storage.workers import active_upload
    from django_filesystem_migrations.uploads import replace_output
    from time import time
    from django_compact_uuid import compact_uuid

    from django.contrib.auth import get_user_model
    from django.db import connection, transaction
    from archivebox.misc.db import sqlite_immediate_transaction_mode
    from django.utils import timezone

    from archivebox.config import CONSTANTS
    from archivebox.crawls.locks import crawl_lifecycle_lock
    from archivebox.crawls.models import Crawl
    from archivebox.machine.models import Process
    from archivebox.workers.filesystem_background_jobs import job_queue

    if connection.in_atomic_block:
        raise ValidationError("Run the ownership transfer outside a database transaction.")
    users = get_user_model().objects
    with crawl_lifecycle_lock(str(crawl_id)):
        crawl = Crawl.objects.select_related("created_by").get(pk=crawl_id)
        new_owner = users.get(pk=owner_id, is_active=True)
        if crawl.created_by_id == owner_id:
            return
        if expected_owner_id is not None and crawl.created_by_id != expected_owner_id:
            raise ValidationError("The Crawl owner changed after this transfer was queued.")
        snapshot = replacement = None
        if snapshot_id:
            # The owner can revoke or redirect a queued transfer. The old
            # request must never move the files after a subsequent edit.
            snapshot = crawl.snapshot_set.filter(pk=snapshot_id, owner_id=owner_id).first()
            if not snapshot:
                return
            # The source crawl may contain unrelated URLs and credentials.
            # Give a single transferred snapshot a crawl of its own.
            replacement = Crawl(
                id=compact_uuid(uuid5(snapshot.pk, f"{crawl.pk}/{new_owner.get_username()}")),
                urls=snapshot.url,
                created_by=new_owner,
                status="sealed" if snapshot.status == "sealed" else "queued",
                retry_at=None if snapshot.status == "sealed" else timezone.now(),
                created_at=snapshot.created_at,
                modified_at=timezone.now(),
                config={"PERMISSIONS": snapshot.permissions or "private"},
            )
        # Legacy timestamp directories have no owner component. Reuse the
        # verified layout migration before calculating either owner's paths.
        storage = archive_storage()
        legacy = crawl.snapshot_set.exclude(fs_version=Snapshot.filesystem.current).exclude(status=Snapshot.DELETING_STATE)
        if snapshot:
            legacy = legacy.filter(pk=snapshot.pk)
        for item in legacy:
            from archivebox.storage.inventory import migrate_local
            from archivebox.storage.maintenance import rescan_snapshot

            migrate_local(item)
            if storage.remote:
                rescan_snapshot(item, storage, migrate=True)
            if snapshot:
                snapshot.refresh_from_db()
        revision = _crawl_revision(crawl, snapshot_id)
        before_name, before_id = crawl.created_by.username, crawl.created_by_id
        counts = dict(done=0, total=0)
        CONSTANTS.ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".crawl-transfer-", dir=CONSTANTS.ARCHIVE_DIR) as temporary:
            operation_id = uuid4()
            copies, moves, snapshots, histories = prepare_crawl_owner_transfer(
                crawl,
                new_owner,
                Path(temporary),
                operation_id=operation_id,
                process_id=process_id,
                counts=counts,
                remote=storage.remote,
                snapshot=snapshot,
                replacement_crawl=replacement,
            )
            roots = {item.output_dir: item.pk for item in snapshots}
            # Retries and setup hooks can leave processes without a result.
            # Only rewrite paths inside this transfer, even when a ConfigSet
            # was shared by many snapshots on different machines.
            changed_processes = []
            if snapshot:
                related = Q(archiveresult__snapshot_id=snapshot.pk) | (
                    Q(process_type__in=("hook", "binary"), created_at__gte=crawl.created_at)
                    & (Q(pwd__endswith=f"/{snapshot.pk}") | Q(pwd__contains=f"/{snapshot.pk}/"))
                )
            else:
                related = Q(archiveresult__snapshot__crawl=crawl) | Q(pk__in=crawl.capture_processes())
            for process in Process.objects.filter(related).only("pwd", "status").distinct():
                pwd = Path(process.pwd)
                if pwd.is_absolute() and (after_pwd := _moved_path(pwd, moves)) is not None:
                    if process.status != Process.StatusChoices.EXITED:
                        raise ValidationError("Finish the Crawl's processes before transferring it.")
                    changed_processes.append((process.pk, process.pwd, str(after_pwd)))

            remote = storage.remote
            staged = []
            published = []
            try:
                if remote:
                    for old, target in moves.items():
                        # Move native storage too, even if this machine has
                        # never cached a single byte of the snapshot.
                        prefix = old.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix() + "/"
                        dest = target.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix() + "/"
                        key = f"core.snapshot:{roots[old]}" if old in roots else f"crawls.crawl:{crawl.pk}"

                        def check(key=key):
                            if active_upload(key, all_machines=True):
                                raise OSError(f"Upload in progress for {key}")

                        check()
                        job_queue.report(process_id, counts, detail=new_owner.get_username())
                        objects = move_snapshot(remote, [dest, prefix], check=check, require_index=False, staged=staged)
                        index_key = dest + CONSTANTS.JSONL_INDEX_FILENAME
                        changed = None
                        if index_key in objects:
                            index = Path(temporary) / CONSTANTS.JSONL_INDEX_FILENAME
                            with remote.open(index_key, "rb") as source, index.open("wb") as out:
                                for chunk in source.chunks():
                                    out.write(chunk)
                            changed = _rewrite_index(index, crawl_id, owner_id, new_owner.get_username(), moves, replacement)
                            if changed:
                                with index.open("rb") as src:
                                    digest = hashlib.file_digest(src, "sha256").hexdigest()
                                    src.seek(0)
                                    replace_output(remote, index_key, src, objects, time(), digest)
                        if objects:
                            # The next upload is deliberately forbidden to
                            # overwrite different bytes. Publish the history
                            # with the owner change while the old keys still
                            # exist for rollback. Never discard a longer or
                            # divergent copy from a different machine.
                            from django.core.files.base import ContentFile

                            name, local = histories.get(target, ("moves.jsonl", None))
                            history = dest + name
                            prior = b""
                            if history in objects:
                                with remote.open(history, "rb") as saved:
                                    prior = saved.read()
                            record = _move_record(operation_id, old, target, changed)
                            body = local.read_bytes() if local else prior + record
                            if not body.removesuffix(record).startswith(prior):
                                raise ValidationError("Ownership transfer histories differ.")
                            if history in objects:
                                replace_output(remote, history, io.BytesIO(body), objects, time(), hashlib.sha256(body).hexdigest())
                            else:
                                saved_name = remote.save(history, ContentFile(body))
                                staged.append((None, saved_name))
                                if saved_name != history:
                                    raise FileExistsError(history)
                        if old in roots:
                            counts["done"] += 1
                for copy, target in copies.items():
                    if target.resolve() != target or os.path.lexists(target):
                        raise ValidationError("A destination Crawl or Snapshot already exists.")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    copy.rename(target)
                    published.append(target)
                with sqlite_immediate_transaction_mode(connection.alias), transaction.atomic():
                    # Reserve the SQLite writer before rechecking the inputs.
                    # A deleted Crawl never matches this update.
                    original = Crawl._base_manager.filter(pk=crawl_id, created_by_id=before_id, modified_at=crawl.modified_at)
                    if not original.select_for_update().exists() or _crawl_revision(crawl, snapshot_id) != revision:
                        raise ValidationError("The Crawl or its snapshots changed during the transfer.")
                    # Bypass the public queueing methods only for this verified
                    # publication. All filesystem work happens outside atomic().
                    if replacement and snapshot:
                        Crawl._base_manager.bulk_create([replacement])
                        updated = Snapshot._base_manager.filter(
                            pk=snapshot_id,
                            crawl_id=crawl_id,
                            owner_id=owner_id,
                            modified_at=snapshot.modified_at,
                        ).update(crawl_id=replacement.pk, owner_id=None, modified_at=timezone.now())
                        if updated != 1:
                            raise ValidationError("The snapshot changed during the transfer.")
                    else:
                        original.update(created_by_id=owner_id, modified_at=timezone.now())
                        Snapshot._base_manager.filter(crawl_id=crawl_id, owner_id=owner_id).update(owner_id=None)
                    for old, pk in roots.items():
                        prefix = old.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix() + "/"
                        target_prefix = moves[old].relative_to(CONSTANTS.ARCHIVE_DIR).as_posix() + "/"
                        File.objects.filter(snapshot_id=pk, path__startswith=prefix).update(
                            path=Concat(Value(target_prefix), Substr("path", len(prefix) + 1), output_field=TextField()),
                        )
                    if (
                        not users.filter(pk=before_id, username=before_name).exists()
                        or not users.filter(
                            pk=owner_id,
                            username=new_owner.get_username(),
                        ).exists()
                    ):
                        raise ValidationError("One of the accounts changed during the transfer.")
                    for process_id, before_pwd, after_pwd in changed_processes:
                        if (
                            Process.objects.filter(
                                pk=process_id,
                                pwd=before_pwd,
                                status=Process.StatusChoices.EXITED,
                            ).update(pwd=after_pwd)
                            != 1
                        ):
                            raise ValidationError("The Crawl's process metadata changed during the transfer.")
            except Exception:
                Crawl.delete_output_paths(published)
                for _, key in staged:
                    delete_if_exists(remote, key)
                raise
        for key, _ in staged:
            if key is not None:
                delete_if_exists(remote, key)
        for item in snapshots:
            old = item.output_dir
            if replacement:
                directory = crawl.output_dir / CONSTANTS.SNAPSHOTS_DIR_NAME / item.extract_domain_from_url(item.url)
                for name in (str(item.pk), str(UUID(str(item.pk)))):
                    link = directory / name
                    if link.is_symlink() and link.resolve() == old.resolve():
                        link.unlink(missing_ok=True)
            item.refresh_from_db()
            item.reconcile_filesystem_links()
            legacy = CONSTANTS.ARCHIVE_DIR / item.timestamp
            if legacy.is_symlink() and legacy.resolve() == old.resolve():
                legacy.unlink(missing_ok=True)
                legacy.symlink_to(os.path.relpath(moves[old], legacy.parent), target_is_directory=True)
        Crawl.delete_output_paths(moves)
