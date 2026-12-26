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
                target_root = next(root for root in paths if old_target.is_relative_to(root))
                if root != target_root and crawl_links.get(source) != old_target:
                    # Replay can share a retained file only under the existing
                    # same-owner/visibility rule, not merely a matching path.
                    if not permitted_shared_file(root, source, old_target.resolve()):
                        raise ValidationError("This archive link cannot be preserved when transferring ownership.")
                target.symlink_to(os.path.relpath(new_target, final_directory))
            else:
                raise ValidationError("Only regular files and archive links can be transferred.")


def _rewrite_index(index: Path, crawl_id: UUID, owner_id: int, username: str, paths: dict[Path, Path]) -> dict | None:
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
            obj.update(created_by=username, created_by_id=owner_id)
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


def prepare_crawl_owner_transfer(crawl, new_owner, destination: Path, *, operation_id: UUID, retire=None) -> dict[Path, Path]:
    """Copy the authorized set for one sealed Crawl into an isolated empty directory.

    The caller must hold the Crawl lifecycle lock and protect the source from
    other mutations. Do not publish the destination or change DB ownership here.
    """
    from archivebox.config import CONSTANTS
    from archivebox.core.models import Snapshot
    from archivebox.uuid_compat import compact_uuid

    destination = destination.resolve(strict=True)
    archive_dir = CONSTANTS.ARCHIVE_DIR.resolve()
    # The temporary tree lives on the destination mount, as with filesystem
    # migration, but outside every replayable Crawl and Snapshot directory.
    if destination.parent != archive_dir or not destination.name.startswith(".crawl-transfer-") or any(destination.iterdir()):
        raise ValidationError("Ownership transfer preparation needs a private empty directory on the archive filesystem.")
    if crawl.status != crawl.StatusChoices.SEALED or crawl.retry_at is not None:
        raise ValidationError("Finish the crawl before transferring it.")
    if new_owner.pk == crawl.created_by_id:
        raise ValidationError("The Crawl already belongs to this user.")
    if crawl.folder_id or crawl.persona_id or crawl.schedule_id or crawl.crawlschedule_set.exists():
        raise ValidationError("Transfer the Crawl's linked folder, persona, or schedule separately.")
    snapshots = list(crawl.snapshot_set.order_by("pk"))
    for snapshot in snapshots:
        if snapshot.status != Snapshot.StatusChoices.SEALED or snapshot.retry_at is not None:
            raise ValidationError("Finish all snapshots before transferring this crawl.")
        if snapshot.fs_version != snapshot._fs_current_version() or snapshot.folder_id:
            raise ValidationError("This transfer requires current-layout snapshots without an assigned folder.")

    old_account = CONSTANTS.USERS_DIR / crawl.created_by.username
    new_account = CONSTANTS.USERS_DIR / new_owner.username
    if old_account.resolve() != old_account or new_account.resolve() != new_account:
        raise ValidationError("Archive account paths must not contain symlinks.")
    current, historical = crawl.output_dir_candidates
    if os.path.lexists(historical):
        raise ValidationError("Move historical Crawl output to its compact directory before transferring ownership.")
    crawl_links = {
        current
        / CONSTANTS.SNAPSHOTS_DIR_NAME
        / Snapshot.extract_domain_from_url(snapshot.url)
        / compact_uuid(snapshot.pk).hex: snapshot.output_dir
        for snapshot in snapshots
    }
    sources = [current, *(snapshot.output_dir for snapshot in snapshots)]
    paths = {source: new_account / source.relative_to(old_account) for source in sources}
    if any(os.path.lexists(path) for path in paths.values()):
        raise ValidationError("A destination Crawl or Snapshot already exists.")

    from archivebox.storage.backends import archive_storage

    remote = archive_storage().remote if retire is not None else None
    prepared = {}
    for source, after in paths.items():
        if source.resolve() != source or after.resolve() != after:
            raise ValidationError("Crawl and Snapshot paths must not contain symlinks.")
        prefix = source.relative_to(archive_dir).as_posix() + "/"
        target = after.relative_to(archive_dir).as_posix() + "/"
        work = destination / str(len(prepared))

        def prepare(objects):
            if not source.exists() and not objects:
                return {}
            work.mkdir()
            if source.exists():
                fd = os.open(source, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    _copy_directory(fd, source, work, paths, crawl_links)
                finally:
                    os.close(fd)
            # A cold node needs only the index and prior move history.
            # Never follow a capture symlink when staging either document.
            for relative in ("index.jsonl", "moves.jsonl", "hashes/moves.jsonl"):
                path = work / relative
                if remote is not None and prefix + relative in objects and not path.exists():
                    if path.parent.resolve() != path.parent:
                        raise ValidationError("Invalid archive metadata path.")
                    path.parent.mkdir(exist_ok=True)
                    with remote.open(prefix + relative, "rb") as src, path.open("xb") as dst:
                        for chunk in src.chunks():
                            dst.write(chunk)
            changed = _rewrite_index(work / CONSTANTS.JSONL_INDEX_FILENAME, UUID(str(crawl.pk)), new_owner.pk, new_owner.username, paths)
            log = work / "moves.jsonl"
            hashes_dir = work / "hashes"
            if (
                not (work / "hashes.json").is_file()
                and not hashes_dir.is_symlink()
                and ((hashes_dir / "hashes.json").is_file() or prefix + "hashes/hashes.json" in objects)
            ):
                hashes_dir.mkdir(exist_ok=True)
                log = hashes_dir / "moves.jsonl"
            event = {
                "operation_id": operation_id.hex,
                "before": source.relative_to(archive_dir).as_posix(),
                "after": after.relative_to(archive_dir).as_posix(),
                "changed_files": [changed] if changed else [],
            }
            with os.fdopen(os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600), "ab") as log_file:
                log_file.write(json.dumps(event).encode("utf-8") + b"\n")
            prepared[work] = after
            if not objects:
                return {}
            replacements = {target + log.relative_to(work).as_posix(): log}
            if changed:
                replacements[target + "index.jsonl"] = work / "index.jsonl"
            return replacements

        if remote is None:
            prepare({})
        else:
            from archivebox.storage.move import move_snapshot

            def check():
                if not type(crawl).objects.filter(pk=crawl.pk, created_by_id=crawl.created_by_id, modified_at=crawl.modified_at).exists():
                    raise ValidationError("The Crawl changed during the transfer.")

            move_snapshot(remote, [target, prefix], check=check, require_index=False, prepare=prepare, retire=retire)
    return prepared


def _crawl_revision(crawl) -> list:
    rows = crawl.snapshot_set.order_by("pk").values_list("pk", "modified_at", "status", "retry_at", "fs_version")
    return [
        crawl.modified_at.isoformat(),
        crawl.status,
        crawl.retry_at.isoformat() if crawl.retry_at else None,
        [
            [str(pk), modified_at.isoformat(), status, retry_at.isoformat() if retry_at else None, fs_version]
            for pk, modified_at, status, retry_at, fs_version in rows
        ],
    ]


def transfer_inactive_crawl_owner(crawl_id: UUID, owner_id: int, *, expected_owner_id: int | None = None) -> None:
    """Move one inactive Crawl from an explicit collection maintenance worker."""
    from uuid import uuid4

    from django.contrib.auth import get_user_model
    from django.db import connection, transaction
    from django.utils import timezone

    from archivebox.config import CONSTANTS
    from archivebox.crawls.locks import crawl_lifecycle_lock
    from archivebox.crawls.models import Crawl
    from archivebox.machine.models import Process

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
        revision = _crawl_revision(crawl)
        before_name, before_id = crawl.created_by.username, crawl.created_by_id
        before_account = CONSTANTS.USERS_DIR / before_name
        after_account = CONSTANTS.USERS_DIR / new_owner.get_username()
        with TemporaryDirectory(prefix=".crawl-transfer-", dir=CONSTANTS.ARCHIVE_DIR) as temporary:
            retire = []
            copies = prepare_crawl_owner_transfer(crawl, new_owner, Path(temporary), operation_id=uuid4(), retire=retire)
            paths = {after: before_account / after.relative_to(after_account) for after in copies.values()}
            moves = {old: new for new, old in paths.items()}
            changed_processes = []
            for process in Process.objects.filter(archiveresult__snapshot__crawl_id=crawl_id).only("pwd", "status"):
                if process.status != Process.StatusChoices.EXITED:
                    raise ValidationError("Finish the Crawl's processes before transferring it.")
                pwd = Path(process.pwd)
                if pwd.is_absolute() and (after_pwd := _moved_path(pwd, moves)) is not None:
                    changed_processes.append((process.pk, process.pwd, str(after_pwd)))

            published = []
            try:
                for copy, target in copies.items():
                    if target.resolve() != target or os.path.lexists(target):
                        raise ValidationError("A destination Crawl or Snapshot already exists.")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    copy.rename(target)
                    published.append(target)
                with transaction.atomic():
                    # Reserve the SQLite writer before rechecking the inputs.
                    # A deleted Crawl never matches this update.
                    updated = Crawl._base_manager.filter(
                        pk=crawl_id,
                        created_by_id=before_id,
                        modified_at=crawl.modified_at,
                    ).update(created_by_id=owner_id, modified_at=timezone.now())
                    if updated != 1 or _crawl_revision(crawl) != revision:
                        raise ValidationError("The Crawl or its snapshots changed during the transfer.")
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
                raise
        # A crawl can have millions of files. Preserve their identities
        # in short statements after switching access, while both copies
        # still exist. Never hold the owner transaction across the tree.
        from itertools import batched

        from django.db.models import TextField, Value
        from django.db.models.functions import Concat, Substr
        from archivebox.storage.models import File

        old = before_account.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix() + "/"
        new = after_account.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix() + "/"
        snapshots = list(crawl.snapshot_set.order_by().values_list("pk", flat=True))
        for page in batched(snapshots, 32):
            rows = File.all_objects.filter(snapshot_id__in=page, path__startswith=old)
            ids = list(rows.values_list("pk", flat=True))
            for batch in batched(ids, 256):
                rows.filter(pk__in=batch).update(
                    path=Concat(Value(new), Substr("path", len(old) + 1), output_field=TextField()),
                )
        Crawl.delete_output_paths(paths.values())

        def check_owner():
            if not Crawl.objects.filter(pk=crawl_id, created_by_id=owner_id).exists():
                raise ValidationError("The Crawl owner changed during cleanup.")

        for remove_sources in retire:
            remove_sources(check_owner)
