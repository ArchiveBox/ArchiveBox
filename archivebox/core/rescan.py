"""Discovery and repair of portable snapshots."""

import heapq
import json
import logging
import os
import re
import shutil
import stat
import tempfile
import threading
import time
import uuid
from collections import Counter
from contextlib import suppress
from itertools import groupby
from pathlib import Path

from django.conf import settings
from django.core.cache import caches
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from rich import print

from archivebox.config import CONSTANTS
from archivebox.config.common import SENSITIVE_CONFIG_VALUE_REDACTED
from archivebox.core.models import ArchiveResult, Snapshot, SnapshotMigrationError
from archivebox.crawls.models import Crawl
from archivebox.storage.cleanup import DELETED_AT, read_deletion_marker
from archivebox.misc.util import parse_date
from archivebox.misc.progress import current_progress, track


logger = logging.getLogger(__name__)


def _directories(parent: Path):
    # Names encode dates / UUIDv7 creation time. Newest first within each
    # subtree, with bounded memory and no traversal into plugin payloads.
    try:
        with os.scandir(parent) as entries:
            paths = [Path(entry.path) for entry in entries if entry.is_dir(follow_symlinks=False)]
    except FileNotFoundError:
        # A move or eviction can remove a parent after it was enumerated.
        return
    yield from sorted(paths, key=lambda path: path.name, reverse=True)


def capture_directories(kind, reverse=False, *, rescan=False):
    dates = []
    for user in _directories(CONSTANTS.USERS_DIR):
        # An explicit local rescan must also notice a directory containing
        # only DELETED_AT.txt. A remote cache cannot authorize deletion.
        if rescan and "archive_remote" not in settings.STORAGES and _marked_deleted(user, None, collect=True, leftovers=False):
            continue
        root = user / kind
        if root.is_symlink() or not root.is_dir():
            continue
        dates.extend(_directories(root))
    dates.sort(key=lambda path: path.name, reverse=not reverse)
    for _, date_group in groupby(dates, key=lambda path: path.name):
        directories = [directory for date in date_group for domain in _directories(date) for directory in _directories(domain)]
        yield from sorted(directories, key=lambda path: path.name, reverse=not reverse)


def _fields(record, names):
    fields = {name: record[name] for name in names.split() if name in record}
    if "config" in fields:
        # Exported placeholders are not executable configuration. Inherit the
        # destination's settings for values that the source did not export.
        fields["config"] = {key: value for key, value in fields["config"].items() if value != SENSITIVE_CONFIG_VALUE_REDACTED}
    return fields


def _dates(record):
    return {name: parse_date(record[name]) for name in ("created_at", "modified_at") if record.get(name)}


def _restore_dates(obj, record):
    dates = _dates(record)
    if dates:
        type(obj).objects.filter(pk=obj.pk).update(**dates)
        for name, value in dates.items():
            setattr(obj, name, value)


def _reconcile_unattributed_output_size(snapshot: Snapshot, directory: Path) -> bool:
    # Legacy imports can retain payloads without any recoverable extractor
    # history. Count their bytes without inventing successful ArchiveResults.
    if snapshot.status != "sealed" or ArchiveResult.objects.filter(snapshot_id=snapshot.pk).exists():
        return False
    generated = {CONSTANTS.JSON_INDEX_FILENAME, CONSTANTS.JSONL_INDEX_FILENAME, CONSTANTS.HTML_INDEX_FILENAME}
    output_size = sum(
        metadata["size"] for path, metadata in ArchiveResult._scan_output_file_map(directory).items() if path not in generated
    )
    if snapshot.output_size == output_size:
        return False
    updated = snapshot.safe_update(
        {"output_size": output_size},
        extra_filter={"status": "sealed", "modified_at": snapshot.modified_at},
    )
    if updated:
        snapshot.write_index_jsonl(output_dir=directory)
    return updated


def _rescan_outputs(directory: Path) -> None:
    results = ArchiveResult.objects.filter(snapshot_id=uuid.UUID(directory.name))
    counts = Counter(result.plugin for result in results)
    for result in results:
        # A directory walk can repair a single result. With siblings it would
        # replace each distinct manifest with every file from the same plugin.
        if counts[result.plugin] == 1:
            result.update_output_metadata_from_filesystem(snapshot_dir=directory, full_scan=True)


def _marked_deleted(directory, snapshot, remote=None, *, collect=False, leftovers=None, state=None):
    """A marker vetoes import even if the writer has not finished it yet."""
    from archivebox.storage.workers import settled

    marker = directory / DELETED_AT
    key = marker.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    if remote is None:
        try:
            if not stat.S_ISREG(marker.lstat().st_mode):
                return True
        except FileNotFoundError:
            return False
    elif not collect and not remote.exists(key):
        return False
    if snapshot is None and leftovers is False and not collect:
        return True
    # A sync client may have replaced the marker's mtime on download.
    # Only the original timestamp in the file controls expiration.
    result = read_deletion_marker(directory, remote)
    if result is None:
        return True
    when, text = result
    expires = when.timestamp() + MARKER_RETENTION
    expired = expires <= time.time()
    if directory.parent == CONSTANTS.USERS_DIR and collect and not expired:
        from archivebox.misc.db import sqlite_immediate_transaction_mode
        from archivebox.workers.archive_jobs import enqueue_archive_user_delete, pending_account_deletion

        # Only the username is shared. Two scanners on the same database
        # can race, so serialize only the queue check and insert, after I/O.
        with sqlite_immediate_transaction_mode("default"), transaction.atomic():
            users = get_user_model().objects.select_for_update().filter(username=directory.name)
            user_id = users.values_list("pk", flat=True).first()
            if user_id is not None and not pending_account_deletion(user_id, "default"):
                enqueue_archive_user_delete(user_id, deleted_at=when)
        return True
    if state is not None and not expired:
        state.get("expired", {}).pop(directory.name, None)
        # Plain Django listdir gives us names without dates. Schedule
        # one GC pass at the earliest actual expiry, not on every walk.
        state["next_gc"] = min(state.get("next_gc", expires), expires)
    if snapshot is None and collect and not expired and not leftovers:
        # Even an old listing timestamp is only a hint. Validate the date
        # before spending a request to prove an expired directory is empty.
        return True
    if snapshot is None and leftovers is None:
        from archivebox.storage.connection import object_page

        # A late sync can restore any output, including a subtree with no
        # manifest. Never enumerate the entire payload in the scanner.
        prefix = key.removesuffix(DELETED_AT)
        if remote is None:
            with os.scandir(directory) as entries:
                leftovers = any(entry.name != DELETED_AT for entry in entries)
        elif (page := object_page(remote, prefix, None, limit=3, recursive=False)) is not None:
            entries, token = page
            leftovers = bool(token) or any(name not in (key, prefix) for name, _, _ in entries)
        else:
            children, files = remote.listdir(prefix)
            leftovers = bool(children or set(files) - {DELETED_AT})
    if state is not None and expired and leftovers:
        # A sync client can give an already expired marker today's
        # mtime. Finish collection after the deletion queue drains.
        pending = state.setdefault("expired", {})
        # This is only an early GC hint for rewritten mtimes. Normal expiry
        # still works when a large restore fills this bounded checkpoint.
        if len(pending) < 4096:
            pending[directory.name] = state.get("started", state.get("walked"))
    if snapshot is None and leftovers:
        from archivebox.storage.cleanup import queue_marked_deletion

        queue_marked_deletion(directory, text.split("\n", 1)[0], remote)
    elif collect and expired:
        from archivebox.misc.db import require_writable
        from archivebox.storage.backends import archive_storage
        from archivebox.storage.connection import delete_if_exists

        # Only an otherwise empty directory can lose its marker. A retry
        # never advances the timestamp or collects the marker itself.
        require_writable()
        delete_if_exists(remote or archive_storage(), key)
        if state is not None:
            state.get("expired", {}).pop(directory.name, None)
        if remote is None:
            with suppress(OSError):
                directory.rmdir()
    elif snapshot and directory == snapshot.get_storage_path_for_version(Snapshot._fs_current_version()):
        settled(Snapshot).filter(pk=snapshot.pk, crawl_id=snapshot.crawl_id, modified_at__lte=when, crawl__status="sealed").request_delete()
    return True


def _reconcile_directory(directory: Path, parents=None, *, automatic=False, manifest=None) -> str:
    loose = directory.parent == CONSTANTS.ARCHIVE_DIR
    snapshot_id = uuid.UUID(directory.name)
    snapshot = Snapshot.objects.select_related("crawl__created_by").filter(pk=snapshot_id).first()
    if not automatic and _marked_deleted(directory, snapshot, collect=snapshot is None and not loose, leftovers=False if loose else None):
        return "Skipped"
    # Filesystem migrations belong to the explicit offline rescan.
    if automatic and snapshot is not None and snapshot.fs_migration_needed:
        return "Skipped"
    if (
        snapshot is not None
        and snapshot.fs_migration_needed
        and directory == snapshot.get_storage_path_for_version(snapshot._fs_current_version())
    ):
        # A failed/interrupted merge can leave this destination alongside the
        # legacy source. Finish the verified migration before requiring its
        # new index or comparing it with the still-legacy DB storage path.
        snapshot.migrate_filesystem_to_current_version()
    if snapshot is not None and snapshot.status != "sealed":
        # Known unfinished captures are valid collection members. Never import
        # an export over them, hydrate partial outputs, or call them corrupt.
        return "Skipped"
    index = manifest or directory / CONSTANTS.JSONL_INDEX_FILENAME
    if index.is_symlink():
        raise ValueError("metadata must not be a symlink")
    if not index.exists():
        if snapshot is None or Path(snapshot.output_dir) != directory or snapshot.status != "sealed":
            raise ValueError("missing index.jsonl; cannot reconstruct an unknown or active snapshot")
        snapshot.write_index_jsonl(output_dir=directory)
        snapshot.reconcile_filesystem_links()
        _reconcile_unattributed_output_size(snapshot, directory)
        return "Repaired"

    # JSONL records are delimited by LF, not Unicode separators inside strings.
    records = []
    with index.open(encoding="utf-8") as source:
        for number, line in enumerate(source, 1):
            if line.strip():
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError as exc:
                    raise ValueError(f"Malformed snapshot JSONL in {index} at line {number}, column {exc.colno}") from exc
    if any(not isinstance(record, dict) for record in records):
        raise ValueError("metadata records must be JSON objects")
    snapshots = [record for record in records if record.get("type") == "Snapshot"]
    if len(snapshots) != 1:
        raise ValueError("expected exactly one Snapshot record")
    record = snapshots[0]
    if uuid.UUID(record["id"]) != snapshot_id:
        raise ValueError("snapshot ID conflicts with directory name")
    if automatic and (record.get("status") != "sealed" or record.get("fs_version") != Snapshot._fs_current_version()):
        return "Skipped"
    if record.get("status") != "sealed":
        raise ValueError("snapshot is not sealed; finish the source capture first")
    version = record.get("fs_version")
    if version not in {Snapshot._fs_current_version(), *Snapshot._FS_VERSION_MIGRATION_PATHS} and not re.fullmatch(
        Snapshot._FS_TIMESTAMP_VERSION,
        str(version),
    ):
        raise ValueError("unsupported filesystem version")
    from archivebox.misc.progress import observe_layout

    observe_layout("Storage" if manifest else "Disk", version)
    crawl_id = uuid.UUID(record["crawl_id"])
    crawl_records = [item for item in records if item.get("type") == "Crawl" and uuid.UUID(item["id"]) == crawl_id]
    crawl_record = crawl_records[0] if crawl_records else {}
    owner = (record.get("created_by_username") or crawl_record.get("created_by")) if loose else directory.parents[3].name
    if not isinstance(owner, str) or not owner or owner in (".", "..") or "/" in owner or "\\" in owner:
        raise ValueError("invalid snapshot owner")
    if record.get("created_by_username", owner) != owner or crawl_record.get("created_by", owner) != owner:
        raise ValueError("crawl owner conflicts with directory path")
    crawl = Crawl.objects.select_related("created_by").filter(pk=crawl_id).first()
    # A sealed snapshot can be exported while the source crawl is still
    # running. Only the destination's live crawl owns local work.
    if automatic and crawl and crawl.status != "sealed":
        return "Skipped"
    imported_crawl = crawl is None
    if crawl and crawl.created_by.username != owner:
        raise ValueError("existing crawl ID belongs to a different owner")
    if snapshot and (snapshot.url != record["url"] or snapshot.crawl_id != crawl_id or snapshot.timestamp != record["timestamp"]):
        raise ValueError("existing snapshot ID has conflicting identity; refusing to overwrite")
    parent_id = uuid.UUID(str(record["parent_snapshot_id"])) if record.get("parent_snapshot_id") else None
    downloaded_at = parse_date(record["downloaded_at"]) if record.get("downloaded_at") else None
    # A copied UUID can be stored at archive/<uuid> or use the historical
    # hyphenated spelling. Validate its original identity before moving it.
    canonical = directory.with_name(snapshot_id.hex)
    # In 0.9.4 output_dir can select the existing hyphenated source.
    # Compare with the computed destination so owner/date/domain still have
    # to match even before the physical directory has been renamed.
    if snapshot and not loose and snapshot.get_storage_path_for_version(Snapshot._fs_current_version()) != canonical:
        destination = snapshot.get_storage_path_for_version(Snapshot._fs_current_version())
        # The same sealed capture can turn up under a second date after
        # a folder merge. Only the date may differ. Use the existing verified
        # migration to fill gaps and retain the source on a byte conflict.
        if (
            not automatic
            or manifest
            or directory.parents[2] != destination.parents[2]
            or directory.parent.name != destination.parent.name
            or os.path.lexists(destination / DELETED_AT)
        ):
            raise ValueError("existing snapshot has a different storage path")
        canonical = destination

    # Validate identities before inserting anything. Never turn an ID collision
    # into a new ID, and never overwrite a newer destination row.
    # write_index_jsonl retains historical hook records before appending the
    # canonical DB rows. The final record for each hook is authoritative.
    results = {(item.get("plugin"), item.get("hook_name", "")): item for item in records if item.get("type") == "ArchiveResult"}.values()
    pending = []
    for result in results:
        if uuid.UUID(result["snapshot_id"]) != snapshot_id:
            raise ValueError("ArchiveResult belongs to another snapshot")
        # Legacy JSON conversion produced records without IDs. Recover these
        # by hook identity while preserving strict collision checks for IDs.
        if not result.get("id"):
            if not ArchiveResult.objects.filter(
                snapshot_id=snapshot_id,
                plugin=result["plugin"],
                hook_name=result.get("hook_name", ""),
            ).exists():
                pending.append(result)
            continue
        result_id = uuid.UUID(result["id"])
        existing = ArchiveResult.objects.filter(pk=result_id).first()
        identity = (snapshot_id, result["plugin"], result.get("hook_name", ""))
        if existing:
            if (existing.snapshot_id, existing.plugin, existing.hook_name) != identity:
                raise ValueError("existing ArchiveResult ID has conflicting identity")
        elif ArchiveResult.objects.filter(snapshot_id=snapshot_id, plugin=identity[1], hook_name=identity[2]).exists():
            raise ValueError("existing hook has a different ArchiveResult ID")
        else:
            pending.append(result)

    if automatic:
        from archivebox.storage.maintenance import pending_deletions
        from archivebox.storage.backends import archive_storage

        # Manifest reads and identity checks may have taken seconds on a
        # mounted drive. Recheck both deletion paths before inserting rows.
        if directory.name in pending_deletions({directory.name}) or _marked_deleted(directory, snapshot, archive_storage().remote):
            return "Skipped"
        if snapshot and not Snapshot.objects.filter(pk=snapshot_id, status="sealed", retry_at=None).exists():
            return "Skipped"
    if automatic and snapshot is None:
        # Reject a copied tree before creating a user, persona or crawl.
        date = parse_date(record.get("bookmarked_at") or record.get("timestamp"))
        if (
            not date
            or date.strftime("%Y%m%d") != directory.parents[1].name
            or Snapshot.extract_domain_from_url(record["url"]) != directory.parent.name
        ):
            raise ValueError("metadata does not match its owner/date/domain directory")
    imported = snapshot is None
    if imported:
        from archivebox.storage.backends import archive_storage

        # A stale sync can restore an index before its individual marker.
        # Leave account deletion to the scanner and block new imports here.
        remote = archive_storage().remote if automatic or manifest else None
        if _marked_deleted(CONSTANTS.USERS_DIR / owner, None, remote, leftovers=False):
            return "Skipped"
        if Snapshot.objects.filter(timestamp=record["timestamp"]).exists():
            raise ValueError("timestamp belongs to another snapshot")
        if Snapshot.objects.filter(crawl_id=crawl_id, url=record["url"]).exists():
            raise ValueError("crawl URL belongs to another snapshot")
        user, _ = get_user_model().objects.get_or_create(
            username=owner,
            defaults={"is_active": False, "password": "!"},
        )
        if crawl is None:
            # Old exports contain only crawl_id. Keep that identity but report
            # that absent crawl metadata cannot be reconstructed exactly.
            if not crawl_record:
                print(f"[yellow]    {directory}: no Crawl record; preserving ID with recovered metadata[/yellow]")
            from archivebox.personas.models import Persona

            persona_id = crawl_record.get("persona_id", record.get("persona_id"))
            persona_name = crawl_record.get("persona_name", record.get("persona_name"))
            persona = Persona.objects.filter(pk=persona_id).first() if persona_id else None
            if persona is None and persona_name:
                # Personas are collection-local credentials. Reuse a destination
                # name without replacing its ID/config; otherwise retain only
                # the exported identity, never a source browser profile.
                defaults = {"created_by": user}
                if persona_id:
                    defaults["id"] = persona_id
                persona = Persona.get_or_create_named(persona_name, defaults=defaults)
            if persona_id and persona is None:
                raise ValueError("unknown persona ID without an exported persona name")
            crawl = Crawl(
                id=crawl_id,
                persona=persona,
                created_by=user,
                status="sealed",
                retry_at=None,
                **_fields(crawl_record, "urls max_depth config tags_str label"),
            )
            crawl.save(force_insert=True)
            _restore_dates(crawl, crawl_record)
        snapshot = Snapshot.create_from_directory(index.parent, crawl=crawl, preserve_identity=True)
        if snapshot is None:
            raise ValueError("invalid snapshot metadata")
        snapshot.config = _fields(record, "config").get("config", {"PERMISSIONS": "private"})
        if not loose and Path(snapshot.get_storage_path_for_version(Snapshot._fs_current_version())) != canonical:
            raise ValueError("metadata does not match its owner/date/domain directory")
        snapshot.save(force_insert=True)
        _restore_dates(snapshot, record)

    moved = loose or directory != canonical
    if moved:
        destination = snapshot.get_storage_path_for_version(Snapshot._fs_current_version())
        if destination.is_symlink() or any(p.is_symlink() for p in destination.parents if p.is_relative_to(CONSTANTS.ARCHIVE_DIR)):
            raise ValueError("snapshot destination traverses a symlink")
        snapshot.migrate_filesystem_to_current_version(source_dir=directory)
        directory = destination
    # A restored copy can fill gaps but must never overwrite newer local edits.
    restored_date = False
    if downloaded_at and not snapshot.downloaded_at:
        restored_date = bool(Snapshot.objects.filter(pk=snapshot.pk, downloaded_at__isnull=True).update(downloaded_at=downloaded_at))
        snapshot.refresh_from_db(fields=["downloaded_at"])
    if parents is not None and parent_id and parent_id != snapshot.pk and not snapshot.parent_snapshot_id:
        parents[snapshot.pk] = (snapshot.crawl_id, parent_id)

    # Each insert is durable. Snapshot.save imports tags with the new row in
    # one DB transaction; subsequent passes only restore missing result IDs.
    # Re-merging source tags here would undo destination removals and renames.
    for result in pending:
        snapshot._create_archive_result_if_missing(result, {}, preserve_identity=bool(result.get("id")))
    if manifest is not None:
        # The local cache can be incomplete. Only the remote inventory can
        # establish sizes and publication, never rewrite the source or links.
        if imported:
            _restore_dates(snapshot, record)
        if imported_crawl:
            _restore_dates(crawl, crawl_record)
        return "Imported" if imported else "Repaired" if pending or restored_date else "Unchanged"
    idless = any(not result.get("id") for result in pending)
    if idless:
        snapshot.hydrate_archiveresult_output_metadata(snapshot_dir=directory)
    if pending:
        # Inserts add each result's bytes independently. Count shared files
        # once for the whole import, just as we do when sealing a capture.
        ArchiveResult.refresh_snapshot_output_sizes({snapshot.pk}, snapshot_dir=directory)
    tags_changed = set(snapshot.tags.values_list("name", flat=True)) != set(Crawl.parse_tag_names(record.get("tags") or ""))
    if idless or tags_changed:
        # Maintenance projects DB edits back to disk. Do not make web tag edits
        # wait for remote storage, or treat the stale export as an edit itself.
        if pending:
            snapshot.refresh_from_db(fields=["output_size"])
        snapshot.write_index_jsonl(output_dir=directory)
    # Crawl.output_dir trusts the DB too; link a legacy crawl at its canonical name.
    snapshot.crawl.migrate_legacy_output_dir()
    link = Path(snapshot.crawl.output_dir) / "snapshots" / snapshot.extract_domain_from_url(snapshot.url) / snapshot_id.hex
    links_ok = link.is_symlink() and link.resolve() == directory.resolve()
    if not links_ok:
        snapshot.reconcile_filesystem_links()
    if snapshot.fs_migration_needed:
        snapshot.migrate_filesystem_to_current_version(source_dir=directory)
    if imported or pending or moved:
        from archivebox.storage.inventory import register_local_snapshot

        register_local_snapshot(snapshot)
    size_changed = _reconcile_unattributed_output_size(snapshot, directory)
    if imported:
        _restore_dates(snapshot, record)
    if imported_crawl:
        _restore_dates(crawl, crawl_record)
    # Unchanged imports retain source metadata, including process/binary records
    # that are historical evidence rather than runnable destination process state.
    return (
        "Imported"
        if imported
        else "Repaired"
        if pending or tags_changed or not links_ok or size_changed or restored_date or moved
        else "Unchanged"
    )


def reconcile_known_snapshots(snapshots, wait_for_turn=None):
    """Explicit metadata / asset repair; normal updates never call this scan."""
    import click

    from archivebox.crawls.locks import crawl_lifecycle_lock

    for snapshot in track(snapshots.filter(status="sealed").paged_iterator(), "Reconciling"):
        if wait_for_turn:
            wait_for_turn()
        with crawl_lifecycle_lock(str(snapshot.crawl_id), blocking=False) as claimed:
            if not claimed:
                raise click.ClickException(f"Crawl {snapshot.crawl_id} is busy. Retry after its current operation finishes.")
            snapshot = (
                Snapshot.objects.select_related("crawl__created_by")
                .filter(pk=snapshot.pk, status="sealed", crawl_id=snapshot.crawl_id)
                .first()
            )
            if snapshot is None:
                continue
            if snapshot.fs_migration_needed:
                snapshot.migrate_filesystem_to_current_version()
            directory = Path(snapshot.output_dir)
            if not directory.is_dir():
                # Canceling queued metadata can seal a row before the runner ever
                # creates storage. There is nothing on disk to reconcile for it.
                if snapshot.downloaded_at is None and not snapshot.archiveresult_set.exists():
                    continue
                raise ValueError(f"Missing snapshot directory: {directory}")
            _reconcile_directory(directory)
            _rescan_outputs(directory)


def _restore_parents(parents):
    # Discovery order is independent of link order. Only link within the
    # original crawl and leave the export intact when a parent is absent.
    for child_id, (crawl_id, parent_id) in parents.items():
        if Snapshot.objects.filter(pk=parent_id, crawl_id=crawl_id).exists():
            Snapshot.objects.filter(pk=child_id, crawl_id=crawl_id, parent_snapshot__isnull=True).update(parent_snapshot_id=parent_id)


# The daemon reserves a page before touching the archive. Even a rolling day
# crossing a page boundary has at most 49 * 20 = 980 discovery operations.
SCAN_INTERVAL = 1800
SCAN_BUDGET = 20
SETTLE_SECONDS = 3600
MARKER_RETENTION = 90 * 86400


def _legacy_name(name):
    return bool(re.fullmatch(r"[0-9]{9,10}(?:[.][0-9]+)?", name)) and Snapshot.is_legacy_archive_dir(Path(name))


def _snapshot_objects(entries, edge):
    """Group one listing by snapshot, carrying only the last prefix across pages."""
    from archivebox.storage.backends import valid_name

    groups = {}
    previous, marked, other = edge or (None, None, False)
    for name, modified, size in entries:
        parts = name.split("/", 6)
        if len(parts) == 2 and parts[1] in (DELETED_AT, CONSTANTS.JSON_INDEX_FILENAME) and _legacy_name(parts[0]):
            parent, filename = parts
        elif len(parts) == 3 and parts[0] == CONSTANTS.USERS_DIR.name and parts[2] == DELETED_AT:
            parent, filename = "/".join(parts[:2]), parts[2]
        elif len(parts) == 7 and parts[6] and parts[0] == CONSTANTS.USERS_DIR.name:
            parent, filename = "/".join(parts[:6]), parts[6]
        else:
            continue
        if parent not in groups and not valid_name(parent):
            continue
        # A split may put a plugin file on either side of the marker.
        # Once both have been seen, suppress even a much later index.jsonl.
        if parent == previous and marked is not None and other:
            continue
        marker, sibling, index = groups.get(parent, (marked, other, None) if parent == previous else (None, False, None))
        if filename == DELETED_AT:
            marker = modified.timestamp() if modified else 0
        else:
            sibling = True
            if filename == (CONSTANTS.JSONL_INDEX_FILENAME if "/" in parent else CONSTANTS.JSON_INDEX_FILENAME):
                index = (modified.timestamp() if modified else 0, size)
        groups[parent] = marker, sibling, index
        edge = (parent, marker, sibling)
    return groups, edge


def _newest_names(directory, remote, eligible):
    # Even one listing can have millions of children. Keep a bounded window
    # and give the runner the CPU regularly while filtering a wide directory.
    def select(names):
        for i, name in enumerate(names):
            if i and i % 4096 == 0:
                time.sleep(0.01)
            if eligible(name):
                yield name

    if remote is None:
        with os.scandir(directory) as entries:
            names = heapq.nlargest(4097, select(entry.name for entry in entries))
    else:
        relative = directory.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
        children, _ = remote.listdir("" if relative == "." else relative)
        names = heapq.nlargest(4097, select(children))
    return list(reversed(names[:4096])), len(names) > 4096


def scan_page(state: dict, budget: int, listings: dict | None = None) -> int:
    """Resume a newest-first walk. Charge even failed stats and empty listings."""
    from archivebox.misc.db import preview_query_budget
    from archivebox.storage.backends import archive_storage, valid_name
    from archivebox.storage.connection import object_page
    from archivebox.storage.maintenance import pending_deletions
    from archivebox.storage.models import File
    from archivebox.workers.archive_jobs import MIGRATE_WORKER_TYPE, RESCAN_WORKER_TYPE, enqueue_snapshot_rescan

    # Persist a cursor, never a second inventory. Never trust a checkpoint
    # path as input to a filesystem operation.
    cursor = tuple(state.get("cursor", ()))
    started = state.setdefault("started", time.time())
    # An existing collection needs no initial backfill of every payload.
    # The File table below distinguishes interrupted imports from intact ones.
    since = state.setdefault("since", started - SETTLE_SECONDS)
    if listings is None:
        listings = {}
    now = time.time()
    remote = archive_storage().remote
    visited = {CONSTANTS.ARCHIVE_DIR}
    candidates = {}
    deleted = set()
    leftovers = {}
    expired = state.get("expired", {})
    sizes = {}
    used = 0

    def mark(path, mtime: float = 0, sibling=None):
        nonlocal used
        # A fresh marker by itself only needs a database check for a
        # deletion from a peer. Never budget a read for an absent row.
        if path.name in expired:
            expired[path.name] = started
        due = mtime <= now - MARKER_RETENTION if mtime else state.get("gc", 0) <= started
        cost = 0
        if sibling or due or path.name in expired:
            cost = 2 if sibling is not None else 4 if remote else 3
        if used + cost > budget:
            return False
        used += cost
        deleted.add(path)
        if cost:
            leftovers[path] = sibling
        candidates[path] = (mtime, None)
        return True

    def collect_account_marker(directory, mtime=None, *, changed=False):
        nonlocal used
        # Reuse the parent stat to pick up a new file immediately. Keep a
        # daily pass for mounts that do not propagate directory mtimes.
        if mtime is None and not changed and started // 86400 == state.get("walked", 0) // 86400:
            return True
        # Reserve the verification read and delete, including the local
        # path check and optional rmdir. The listing may already give us
        # the timestamp, in which case we need no extra metadata calls.
        if used + (2 if mtime is not None else 4 if remote else 5) > budget:
            return False
        try:
            if mtime is None:
                used += 1
                marker = directory / DELETED_AT
                if remote is None:
                    mtime = marker.lstat().st_mtime
                else:
                    key = marker.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
                    if not remote.exists(key):
                        return True
                    used += 1
                    with suppress(NotImplementedError):
                        mtime = remote.get_modified_time(key).timestamp()
                # Flat listings have already checked all usernames in one query.
                if mtime and mtime > now - MARKER_RETENTION and not get_user_model().objects.filter(username=directory.name).exists():
                    return True
            # Even a new mtime can hide an expired timestamp after a sync.
            used += 2 if remote else 4
            _marked_deleted(directory, None, remote, collect=True, leftovers=False)
        except FileNotFoundError:
            pass
        return True

    def visit_objects():
        nonlocal used
        # One page at a time, no delimiter and no per-object metadata
        # requests. Replay a dense page from the last offset after draining
        # the bounded job. Only the provider cursor survives a restart.
        # A single paginated walk of the configured archive root also
        # sees 0.7.x timestamps. Never list a second copy of the users tree.
        while used + 2 <= budget:
            page = object_page(remote, "", state.get("token"))
            if page is None:
                if now >= state.get("next_legacy", 0):
                    visit_legacy()
                return visit(CONSTANTS.USERS_DIR)
            used += 2  # reserve a retry for the storage client
            entries, token = page
            groups, edge = _snapshot_objects(entries, state.get("edge"))
            # A clean marker costs no storage requests, and a page full of
            # them must not displace new manifests from the discovery budget.
            # A peer can still have a live database row to reconcile once.
            fresh_users = {
                parent.split("/")[1]
                for parent, (marker, _, _) in groups.items()
                if marker and marker > now - MARKER_RETENTION and parent.count("/") == 1
            }
            if fresh_users:
                fresh_users.difference_update(get_user_model().objects.filter(username__in=fresh_users).values_list("username", flat=True))
            fresh = {
                parent.rsplit("/", 1)[-1]
                for parent, (marker, sibling, _) in groups.items()
                if marker is not None
                and marker > now - MARKER_RETENTION
                and not sibling
                and parent.count("/") != 1
                and re.fullmatch("[0-9a-f]{32}", parent.rsplit("/", 1)[-1])
            }
            fresh.difference_update(expired)
            if fresh:
                with transaction.atomic(), preview_query_budget("default"):
                    fresh.difference_update(pk.hex for pk in Snapshot.objects.filter(pk__in=list(fresh)).values_list("pk", flat=True))
            offset = state.pop("offset", 0)
            for i, (parent, (marker, sibling, index)) in enumerate(groups.items()):
                if i < offset or (marker is None and index is None):
                    continue
                if marker is not None and parent.count("/") == 1:
                    if parent.split("/")[1] in fresh_users:
                        continue
                    if not collect_account_marker(CONSTANTS.ARCHIVE_DIR / parent, marker):
                        state["offset"] = i
                        return False
                    continue
                try:
                    (path,) = rescan_paths([parent])
                except ValueError:
                    continue
                if marker is not None and not sibling and path.name in fresh:
                    continue
                if len(candidates) + len(legacy) >= SCAN_BUDGET:
                    state["offset"] = i
                    return False
                if path.parent == CONSTANTS.ARCHIVE_DIR:
                    if marker is None and index is not None:
                        legacy.append(parent)
                    continue
                if marker is not None:
                    # Absence from one object page cannot prove emptiness.
                    if not mark(path, marker, True if sibling else None):
                        state["offset"] = i
                        return False
                elif path not in deleted:
                    index_time, sizes[path] = index
                    candidates[path] = (0, index_time)
            if not token:
                state.pop("token", None)
                state.pop("edge", None)
                return True
            # Keep the incoming edge while replaying a partially drained page.
            state["edge"] = edge
            state["token"] = token
            if len(candidates) + len(legacy) >= SCAN_BUDGET:
                break
        return False

    def visit(directory: Path, parts: tuple = ()) -> bool:
        nonlocal used
        # Read only names. DirEntry.is_dir could stat every entry on mounts
        # without d_type before we ever check the page budget.
        if used + (3 if len(parts) == 4 else 2) > budget:
            return False
        try:
            relative = directory.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
            info = None
            if remote is None:
                used += 1
                info = directory.lstat()
                if not stat.S_ISDIR(info.st_mode):
                    return True
            if len(parts) == 4:
                used += 1
                index = directory / CONSTANTS.JSONL_INDEX_FILENAME
                if remote is not None:
                    children, files = remote.listdir(relative)
                    if DELETED_AT in files:
                        return mark(directory, sibling=bool(children or set(files) - {DELETED_AT}))
                    if index.name in files:
                        key = relative + "/" + index.name
                        used += 1
                        try:
                            candidates[directory] = (0, remote.get_modified_time(key).timestamp())
                        except NotImplementedError:
                            used += 1
                            sizes[directory] = remote.size(key)
                            candidates[directory] = (0, 0)
                    return True
                assert info is not None
                try:
                    marker = (directory / DELETED_AT).lstat()
                except FileNotFoundError:
                    pass
                else:
                    sibling = None
                    if marker.st_mtime > now - MARKER_RETENTION and directory.name not in expired:
                        # The parent mtime changes when a sync client restores
                        # a child. Unchanged directories need no second walk.
                        if info.st_mtime >= state.get("walked", 0):
                            used += 1
                            with os.scandir(directory) as entries:
                                sibling = any(entry.name != DELETED_AT for entry in entries)
                    return mark(directory, marker.st_mtime, sibling)
                used += 1
                try:
                    manifest = index.lstat()
                except FileNotFoundError:
                    candidates[directory] = (info.st_mtime, None)
                else:
                    if stat.S_ISREG(manifest.st_mode):
                        sizes[directory] = manifest.st_size
                        candidates[directory] = (info.st_mtime, manifest.st_mtime)
                return True
            if directory not in listings:
                # Bound memory even if one domain has millions of captures.
                # Keep the unfinished ancestors between ticks, never open
                # descriptors or a directory-sized list in the orchestrator.
                def eligible(name):
                    if (
                        not valid_name(name)
                        or "/" in name
                        or name.startswith(".")
                        or (len(parts) == 1 and not re.fullmatch("[0-9]{8}", name))
                    ):
                        return False
                    if len(parts) == 3 and not re.fullmatch("[0-9a-f]{32}", name):
                        return False
                    key = (*parts, name)
                    return not cursor or (key <= cursor[: len(key)] and key != cursor)

                used += 1
                listings[directory] = _newest_names(directory, remote, eligible)
            names, more = listings[directory]
            visited.add(directory)
        except (FileNotFoundError, NotADirectoryError):
            return True
        except OSError:
            logger.warning("Unable to scan %s", directory, exc_info=True)
            return True

        while names:
            name = names.pop()
            key = (*parts, name)
            path = directory / name
            changed = False
            if not parts and remote is not None:
                path /= CONSTANTS.SNAPSHOTS_DIR_NAME
            elif not parts:
                # A symlink at the user boundary must never lead into another
                # owner's tree. The fixed snapshots component is checked too.
                if used >= budget:
                    names.append(name)
                    return False
                used += 1
                try:
                    user_stat = path.lstat()
                    is_directory = stat.S_ISDIR(user_stat.st_mode)
                except OSError:
                    state["cursor"] = key
                    continue
                if not is_directory:
                    state["cursor"] = key
                    continue
                path /= CONSTANTS.SNAPSHOTS_DIR_NAME
                changed = user_stat.st_mtime >= state.get("walked", 0)
            if not parts and (not cursor or key != cursor[:1]):
                if not collect_account_marker(path.parent, changed=changed):
                    names.append(name)
                    return False
            if not visit(path, key):
                names.append(name)
                return False
            state["cursor"] = key
        del listings[directory]
        return not more

    legacy = []

    def visit_legacy():
        nonlocal used
        # Scan the flat timestamp namespace independently. A huge legacy
        # import must leave budget for current captures and vice versa.
        root = CONSTANTS.ARCHIVE_DIR
        before = state.get("legacy_before", "")
        limit = min(3, (budget - used - int(root not in listings)) // 2)
        if limit < 1:
            state["legacy_before"] = before
            return
        # Keep the same bounded window as the users/ walk. Re-listing a
        # flat archive for every three timestamps becomes quadratic.
        if root not in listings:
            used += 1

            def eligible(name):
                return (not before or name < before) and _legacy_name(name)

            try:
                listings[root] = _newest_names(root, remote, eligible)
            except FileNotFoundError:
                listings[root] = ([], False)
        names, more = listings[root]
        for _ in range(min(limit, len(names))):
            name = names.pop()
            state["legacy_before"] = name
            path = root / name
            try:
                used += 1
                if remote is not None:
                    _, files = remote.listdir(name)
                    if CONSTANTS.JSON_INDEX_FILENAME in files and DELETED_AT not in files:
                        legacy.append(name)
                    continue
                if not stat.S_ISDIR(path.lstat().st_mode):
                    continue
                used += 1
                if stat.S_ISREG((path / CONSTANTS.JSON_INDEX_FILENAME).lstat().st_mode):
                    legacy.append(name)
            except OSError:
                continue
        if not names:
            del listings[root]
        if not names and not more:
            state.pop("legacy_before", None)
            state["next_legacy"] = now + SETTLE_SECONDS

    if remote is None and ("legacy_before" in state or now >= state.get("next_legacy", 0)):
        visit_legacy()
    complete = visit_objects() if remote is not None else visit(CONSTANTS.USERS_DIR)
    if remote is None and not legacy and "legacy_before" not in state and now >= state.get("next_legacy", 0):
        visit_legacy()
    # Evicted paths can return before visiting their cached descendants.
    # Retain only unfinished ancestors on this page and the legacy window.
    for directory in listings.keys() - visited:
        del listings[directory]
    if complete:
        state.pop("cursor", None)
        state.pop("started")
        # Another device may have already collected an overdue retry.
        # Keep only the ones still present on this walk.
        if expired:
            for name in list(expired):
                if expired[name] != started:
                    del expired[name]
        state["walked"] = started
        # An edit observed while still fresh must be eligible after settling.
        state["since"] = started - SETTLE_SECONDS
    if not candidates and not legacy:
        return used

    # No transaction, cursor or database connection from the scheduler is
    # shared with the walk. Limit just these indexed reads, never mount I/O.
    with transaction.atomic(), preview_query_budget("default"):
        pending = pending_deletions({path.name for path in candidates})
        rows = Snapshot.objects.filter(pk__in=[uuid.UUID(path.name) for path in candidates])
        known = {
            pk.hex: (status, retry, modified.timestamp())
            for pk, status, retry, modified in rows.values_list("pk", "status", "retry_at", "modified_at")
        }
        # Registration follows the last result insert. A crash between those
        # writes must not leave a partially imported snapshot permanently hidden.
        indexes = [
            (path / CONSTANTS.JSONL_INDEX_FILENAME).relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
            for path in candidates
            if path.name in known
        ]
        registered = dict(File.objects.filter(snapshot_id__in=known.keys(), path__in=indexes).values_list("path", "size"))

    def priority(path):
        mtime, index_time = candidates[path]
        return path not in deleted, max(mtime, index_time or 0) > now - SETTLE_SECONDS, path.name in known

    paths = []
    for path in sorted(candidates, key=priority):
        if path.name in pending:
            continue
        mtime, index_time = candidates[path]
        previous = known.get(path.name)
        if previous is None:
            if path in leftovers:
                try:
                    _marked_deleted(path, None, remote, collect=True, leftovers=leftovers[path], state=state)
                except Exception:
                    # A read-only bucket must still be able to import changes.
                    logger.warning("Unable to check deletion marker for %s", path.name, exc_info=True)
            if index_time is None or path in deleted:
                continue
        else:
            status, retry, modified = previous
            if status != "sealed" or retry is not None:
                continue
            if path not in deleted:
                changed = max(mtime, index_time or 0, modified)
                key = (path / CONSTANTS.JSONL_INDEX_FILENAME).relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
                same = key in registered and (path not in sizes or sizes[path] == registered[key])
                if changed > now - SETTLE_SECONDS or (index_time is not None and same and changed <= since):
                    continue
        paths.append(path.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix())

    if complete and "next_gc" in state:
        due = state.pop("next_gc")
        state["gc"] = min(due, state["gc"]) if state.get("gc", 0) > started else due
    # One walk can discover multiple kinds of work. Publish the bounded
    # batches together only after all storage operations have finished.
    batches = {MIGRATE_WORKER_TYPE: legacy, RESCAN_WORKER_TYPE: paths}
    if any(batches.values()):
        with transaction.atomic():
            state["jobs"] = {kind: str(enqueue_snapshot_rescan(items, worker_type=kind).pk) for kind, items in batches.items() if items}
    return used


def rescan_paths(paths: list[str]) -> list[Path]:
    """Accept only timestamp directories and canonical snapshot paths."""
    if not 0 < len(paths) <= SCAN_BUDGET:
        raise ValueError("Invalid snapshot batch size")
    directories = []
    for path in paths:
        if _legacy_name(path):
            directories.append(CONSTANTS.ARCHIVE_DIR / path)
            continue
        users, owner, kind, day, domain, name = Path(path).parts
        if (
            users != CONSTANTS.USERS_DIR.name
            or kind != CONSTANTS.SNAPSHOTS_DIR_NAME
            or owner.startswith(".")
            or domain.startswith(".")
            or not re.fullmatch("[0-9]{8}", day)
            or not re.fullmatch("[0-9a-f]{32}", name)
        ):
            raise ValueError("Invalid snapshot path")
        directories.append(CONSTANTS.ARCHIVE_DIR / path)
    return directories


def _reconcile_remote_legacy(path, storage):
    """Stage just the index. The existing storage migration verifies and moves the payload."""
    from archivebox.storage.inventory import snapshot_roots
    from archivebox.storage.maintenance import pending_deletions, rescan_snapshot
    from archivebox.storage.workers import settled

    remote = storage.remote
    prefix = path.name + "/"
    if remote.exists(prefix + DELETED_AT):
        return
    with tempfile.TemporaryDirectory() as tmp:
        # The directory name preserves fractional timestamps truncated by 0.7.x.
        root = Path(tmp) / path.name
        root.mkdir()
        index = root / CONSTANTS.JSON_INDEX_FILENAME
        with remote.open(prefix + index.name, "rb") as source, index.open("wb") as dest:
            shutil.copyfileobj(source, dest)
        snapshot = Snapshot.load_from_directory(root) or Snapshot.create_from_directory(root, remote=remote)
        if snapshot is None:
            raise ValueError("Invalid legacy snapshot index")
        if snapshot.timestamp != path.name or snapshot.pk.hex in pending_deletions({snapshot.pk.hex}):
            return
        if snapshot.status != "sealed" or snapshot.retry_at is not None or snapshot.crawl.status != "sealed":
            return
        target = snapshot_roots(snapshot)[0].relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
        if remote.exists(target + "/" + DELETED_AT):
            return
        if snapshot._state.adding:
            snapshot.save(force_insert=True)
        else:
            snapshot._validate_migration_metadata_identity(index)
        if not settled(Snapshot).filter(pk=snapshot.pk, crawl__status="sealed").exists():
            return
        snapshot.reconcile_with_index(output_dir=root, update_existing_archive_results=False)
        snapshot.refresh_from_db()
        # Other devices need a sealed, current-format export with the same
        # IDs and history. Keep the original index.json byte-for-byte.
        snapshot.write_index_jsonl(output_dir=root, snapshot_record={**snapshot.to_json(), "fs_version": Snapshot._fs_current_version()})
        rescan_snapshot(snapshot, storage, migrate=True, manifest=root / CONSTANTS.JSONL_INDEX_FILENAME)


def reconcile_rescan(directories: list[Path], process_id=None) -> None:
    """Consume a page outside the scanner and outside database transactions."""
    from archivebox.crawls.locks import crawl_lifecycle_lock
    from archivebox.misc.db import require_writable
    from archivebox.storage.inventory import register_local_snapshot
    from archivebox.storage.models import File
    from archivebox.storage.workers import settled
    from archivebox.storage.backends import archive_storage
    from archivebox.storage.maintenance import pending_deletions, rescan_snapshot
    from archivebox.workers.archive_jobs import archive_progress

    storage = archive_storage()
    remote = storage.remote
    cache = caches["progress"]
    errors = 0
    parents = {}
    # Start the shared timer only after rechecking eligibility. A busy
    # scanner can spend a long time ruling out directories without a
    # single import, migration or file transfer.
    started = None

    def report():
        nonlocal started
        if process_id:
            started = started or time.time()
            archive_progress(
                process_id,
                done,
                len(directories),
                detail=path.parent.name if path.parent != CONSTANTS.ARCHIVE_DIR else "",
                start=started,
            )

    for done, path in enumerate(directories):
        try:
            require_writable()
            # Ownership transfers, deletions and cloud placeholders can all
            # change the path between discovery and the actual import.
            if path.name in pending_deletions({path.name}):
                continue
            if remote is None and (
                path.is_symlink() or any(p.is_symlink() for p in path.parents if p.is_relative_to(CONSTANTS.USERS_DIR)) or not path.is_dir()
            ):
                continue
            if path.parent == CONSTANTS.ARCHIVE_DIR:
                report()
                if remote is None:
                    from archivebox.cli.archivebox_update import drain_old_archive_dirs

                    errors += drain_old_archive_dirs(directories=[path])["errors"]
                else:
                    _reconcile_remote_legacy(path, storage)
                continue
            pk = uuid.UUID(path.name)
            snapshot = Snapshot.objects.select_related("crawl__created_by").filter(pk=pk).first()
            if snapshot and (snapshot.status != "sealed" or snapshot.retry_at is not None):
                continue
            if _marked_deleted(path, snapshot, remote):
                continue
            if remote is not None:
                if snapshot and not settled(Snapshot).filter(pk=pk, crawl__status="sealed").exists():
                    continue
                name = (path / CONSTANTS.JSONL_INDEX_FILENAME).relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
                report()
                with tempfile.TemporaryDirectory() as tmp:
                    manifest = Path(tmp) / CONSTANTS.JSONL_INDEX_FILENAME
                    with remote.open(name, "rb") as source, manifest.open("wb") as dest:
                        for chunk in source.chunks():
                            dest.write(chunk)
                    outcome = _reconcile_directory(path, parents, automatic=True, manifest=manifest)
                if outcome != "Skipped":
                    rescan_snapshot(Snapshot.objects.get(pk=pk), storage)
            elif snapshot is None:
                report()
                outcome = _reconcile_directory(path, parents, automatic=True)
            else:
                crawl_id = snapshot.crawl_id
                # Slow stats on a mount should never reserve a crawl. Only
                # claim existing captures when we may rewrite files, and
                # reject a change in ownership or activity while we waited.
                ready = settled(Snapshot).filter(pk=pk, crawl_id=crawl_id, crawl__status="sealed")
                snapshot = ready.first()
                if snapshot is None:
                    continue
                index = path / CONSTANTS.JSONL_INDEX_FILENAME
                changed = max(path.stat().st_mtime, index.lstat().st_mtime if index.exists() else 0, snapshot.modified_at.timestamp())
                if changed > time.time() - SETTLE_SECONDS:
                    continue
                with crawl_lifecycle_lock(str(crawl_id), blocking=False, concurrent=True) as claimed:
                    if not claimed or not ready.filter(modified_at=snapshot.modified_at).exists():
                        continue
                    report()
                    outcome = _reconcile_directory(path, parents, automatic=True)
                    if outcome != "Skipped":
                        path = snapshot.get_storage_path_for_version(Snapshot._fs_current_version())
                        index = path / CONSTANTS.JSONL_INDEX_FILENAME
                        if not File.objects.filter(snapshot_id=pk, path=index.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()).exists():
                            register_local_snapshot(snapshot)
                        _rescan_outputs(path)
            if outcome != "Skipped":
                logger.info("%s snapshot %s", outcome, path.name)
                # A parent may be on a later page. Keep only unresolved links
                # in local scratch, with the same crawl check as offline repair.
                waiting = cache.get(f"rescan-parents:{pk.hex}")
                if waiting:
                    _restore_parents(waiting)
                    cache.delete(f"rescan-parents:{pk.hex}")
        except Exception as err:
            # Storage SDKs expose different exceptions. One unavailable
            # object must not prevent ingestion of the rest of this page.
            errors += 1
            logger.warning("Unable to reconcile %s: %s", path, err)
    _restore_parents(parents)
    for child, (crawl, parent) in parents.items():
        if not Snapshot.objects.filter(pk=parent).exists():
            key = f"rescan-parents:{parent.hex}"
            waiting = cache.get(key, {})
            # A missing parent may never arrive. Bound both one fan-out
            # and its lifetime in the disposable progress cache.
            if len(waiting) < 4096:
                waiting[child] = (crawl, parent)
                cache.set(key, waiting, timeout=MARKER_RETENTION)
    if errors:
        raise ValueError(f"{errors} snapshot(s) could not be reconciled")


def _scan_candidates():
    from django.db.models import Exists, OuterRef, Q
    from archivebox.storage.models import File
    from archivebox.storage.workers import settled

    # Legacy captures may have no download timestamp. Use existing inventory
    # evidence without touching storage for an empty bookmark.
    return settled(Snapshot).filter(
        Q(downloaded_at__isnull=False)
        | Q(output_size__gt=0)
        | Exists(File.objects.filter(snapshot_id=OuterRef("pk")))
        | Exists(ArchiveResult.objects.filter(snapshot_id=OuterRef("pk"))),
    )


def scan_plugins(config, scanner, history=None):
    """Check recent downloads and spend a share of the discovery page on older rows."""
    from datetime import timedelta
    from django.utils import timezone
    from archivebox.machine.models import Process
    from archivebox.plugins.host import plugin_command_env
    from archivebox.plugins.updates import scan_jobs
    from archivebox.workers.archive_jobs import enqueue_snapshot_rescan

    if "jobs" not in scanner:
        scanner["jobs"] = scan_jobs(config)
    jobs = scanner["jobs"]
    if not jobs:
        return 0
    if pending := scanner.get("pending"):
        active = Process.objects.filter(pk__in=pending).exclude(status=Process.StatusChoices.EXITED)
        if statuses := set(active.values_list("status", flat=True)):
            if statuses == {Process.StatusChoices.QUEUED}:
                scanner["queued"] = True
            return 0
        scanner.pop("pending")

    # The indexed download range catches new peer writes promptly. The
    # bounded overlap also covers a seal committed just after a previous poll.
    recent = list(
        Snapshot.objects.filter(downloaded_at__gte=timezone.now() - timedelta(minutes=5))
        .order_by("-downloaded_at")
        .values_list("pk", flat=True)[:16],
    )
    used = 0
    for task, job in jobs.items():
        try:
            seen = scanner.setdefault(task, set())
            seen.intersection_update(recent)
            fresh = [pk for pk in recent if pk not in seen]
            page = []
            size = 0
            # Limit *before* checking leases, even for millions of queued
            # bookmarks. Reserve at least half of each page for storage.
            key = ":".join(task)
            if history is not None and used < SCAN_BUDGET // 2:
                rows = Snapshot.objects.order_by("-pk")
                if before := history.get(key):
                    rows = rows.filter(pk__lt=before)
                # Charge a single batched lookup once and each individual
                # membership request separately. Failed probes count too.
                batch = job.get("scan_batch_size", SCAN_BUDGET)
                share = max(1, SCAN_BUDGET // (2 * len(jobs)))
                size = min(SCAN_BUDGET - len(fresh), batch * share)
                page = list(rows.values_list("pk", flat=True)[:size])
                if not page:
                    history.pop(key, None)
                used += (len(page) + batch - 1) // batch
            if not fresh and not page:
                continue
            ready = set(_scan_candidates().filter(pk__in=fresh + page).values_list("pk", flat=True))
            ids = [pk.hex for pk in dict.fromkeys(fresh + page) if pk in ready]
            if ids:
                if "env" not in scanner:
                    scanner["env"] = {**plugin_command_env(config), "DATA_DIR": str(CONSTANTS.DATA_DIR)}
                missing = set(job["scan"](scanner["env"], ids))
                if paths := [pk for pk in ids if pk in missing]:
                    with transaction.atomic():
                        queued = enqueue_snapshot_rescan(paths, worker_type=job.get("worker_type", task[0]))
                    scanner.setdefault("pending", []).append(queued.pk)
                    scanner["queued"] = True
            seen.update(ready.intersection(recent))
            if page and history is not None:
                history[key] = page[-1].hex if len(page) == size else None
        except Exception as error:
            logger.warning("Deferring %s scan: %s", task[0], error)
    return used


def reconcile_plugin(task, ids, process_id=None):
    """A queued repair may have been overtaken by publication or a manual update."""
    from archivebox.config.common import get_config
    from archivebox.plugins.host import plugin_command_env
    from archivebox.plugins.updates import process_snapshot, scan_jobs
    from archivebox.storage.backends import UploadPending
    from archivebox.workers.archive_jobs import archive_progress

    config = get_config()
    job = scan_jobs(config).get(task)
    if not job or not 0 < len(ids) <= SCAN_BUDGET:
        raise ValueError("Invalid plugin update job")
    env = {**plugin_command_env(config), "DATA_DIR": str(CONSTANTS.DATA_DIR)}
    eligible = _scan_candidates()
    missing = set(job["scan"](env, ids))
    errors = 0
    # A peer may have finished some or all of this page since discovery.
    started = time.time()
    for done, pk in enumerate(pk for pk in ids if pk in missing):
        if process_id:
            archive_progress(process_id, done, len(missing), start=started)
        try:
            process_snapshot(eligible, pk, job, task[0], env)
        except UploadPending:
            # Peer publication is independent of the DB seal. Retry on
            # the next pass without blocking the rest of the page.
            continue
        except Exception as error:
            errors += 1
            logger.warning("%s failed for %s: %s", task[0], pk, error)
    if errors:
        raise ValueError(f"{errors} snapshot(s) could not be updated")


# The daemon can re-enter its loop after a database disconnect. Keep
# ownership here so a stalled mount cannot accumulate scanner threads.
_rescan_thread: threading.Thread | None = None
_rescan_listings: dict[Path, tuple[list[str], bool]] = {}


def start_continuous_rescan(config, state, *, history):
    global _rescan_thread
    if _rescan_thread is not None and _rescan_thread.is_alive():
        return
    _rescan_thread = threading.Thread(
        target=continuous_rescan,
        args=(_rescan_listings,),
        kwargs={"config": config, "state": state, "history": history},
        name="snapshot-rescan",
        daemon=True,
    )
    _rescan_thread.start()


def continuous_rescan(listings: dict | None = None, *, config=None, state=None, history=True) -> None:
    """Run one bounded pass in the orchestrator's background thread."""
    from django.db import DatabaseError, connection, connections
    from archivebox.machine.models import Process
    from archivebox.storage import backends
    from archivebox.storage.workers import read_checkpoint, save_checkpoint
    from archivebox.workers.archive_jobs import worker_types
    from archivebox.storage.cleanup import destination

    checkpoint = CONSTANTS.CACHE_DIR / "storage" / "rescan.json"
    busy_timeout = None
    try:
        from archivebox.workers.resource_admission import resource_admission

        # Measure on this thread so admission itself cannot delay dispatch.
        # Leave available RAM for requests and captures, even on swap hosts.
        if resource_admission.resource_pressure() or not resource_admission.memory_headroom(
            minimum_free=settings.CONFIG.MEMORY_MIN_FREE,
            include_swap=False,
            respect_high=True,
        ):
            return
        # This connection belongs exclusively to this one background tick.
        # Don't wait for a writer or pool altered settings on another request.
        with connection.cursor() as cursor:
            if connection.vendor == "sqlite":
                busy_timeout = cursor.execute("PRAGMA busy_timeout").fetchone()[0]
                cursor.execute("PRAGMA busy_timeout = 0")
            else:
                cursor.execute("SET lock_timeout = '100ms'")
                cursor.execute("SET statement_timeout = '250ms'")
        scanner = state
        if scanner is not None:
            # Recent indexing never polls the filesystem checkpoint.
            if not history or time.monotonic() < scanner.get("storage", 0):
                scan_plugins(config, scanner)
                return
            scanner["storage"] = time.monotonic() + SCAN_INTERVAL
        state = read_checkpoint(checkpoint)
        now = time.time()
        if state.get("next", 0) > now:
            return
        # Don't queue duplicate jobs. A primary-key lookup avoids scanning
        # the entire Process history on every tick.
        if jobs := state.pop("jobs", {}):
            with transaction.atomic():
                previous = list(
                    Process.objects.filter(pk__in=jobs.values(), worker_type__in=worker_types(scanned=True)).values("status", "exit_code"),
                )
            if any(job["status"] != Process.StatusChoices.EXITED for job in previous):
                return
            if any(job["exit_code"] != 0 for job in previous):
                state["since"] = state.get("previous_since", state.get("since", now - SETTLE_SECONDS))
        # A continuation token belongs to one destination. Never send it
        # to another account after a storage configuration change.
        target = destination() if "archive_remote" in settings.STORAGES else None
        if target != state.get("target"):
            state.clear()
            state["target"] = target
            if listings is not None:
                listings.clear()
        state["previous_since"] = state.get("since", now - SETTLE_SECONDS)
        state["next"] = now + SCAN_INTERVAL
        # Continuation tokens can expire. Reserve the interval first, but
        # restart from the root on the next tick if this page fails.
        save_checkpoint(checkpoint, {k: v for k, v in state.items() if k not in ("token", "offset", "edge")})
        used = 0
        if scanner is not None:
            try:
                used = scan_plugins(config, scanner, state.setdefault("plugins", {}))
            except Exception:
                logger.exception("Background plugin scan failed")
        used += scan_page(state, SCAN_BUDGET - used, listings)
        if scanner is not None and (jobs := state.get("jobs")):
            scanner.setdefault("pending", []).extend(jobs.values())
            scanner["queued"] = True
        save_checkpoint(checkpoint, state)
        logger.debug("Rescan used %d discovery operations", used)
    except Exception as error:
        # A failed enqueue must resume from the durable cursor, not from
        # the partially consumed in-memory directory names.
        if listings is not None:
            listings.clear()
        if isinstance(error, DatabaseError):
            logger.warning("Deferring snapshot rescan: %s", error)
        else:
            logger.exception("Background snapshot rescan failed")
    finally:
        # SQLite may return the raw handle to the orchestrator's idle pool.
        # Restore the caller's setting even when an insert lost a write race.
        try:
            if busy_timeout is not None and connection.connection is not None:
                connection.connection.execute(f"PRAGMA busy_timeout={int(busy_timeout)}")
        finally:
            connections.close_all()
            with suppress(OSError):
                backends.close_thread_storage()


def rescan_snapshots(wait_for_turn=None, reverse=False, scan_legacy=None):
    stats: dict[str, int] = dict.fromkeys(("Imported", "Repaired", "Unchanged", "Skipped", "Errors"), 0)
    print("[*] Rescanning snapshot directories (O(N), orphans first; completed records are reused)...")
    # The set already retains all IDs. Stream them without also filling the
    # QuerySet result cache before displaying the first count.
    ids = Snapshot.objects.values_list("pk", flat=True).iterator(chunk_size=2000)
    known = {str(pk) for pk in track(ids, "Reading")}
    # Two streaming passes avoid enumerating the entire archive before the
    # first import. Rows imported before interruption move to the second pass
    # next time; only one day's directory names are held in memory at a time.
    parents = {}
    # Only explicit rescans discover top-level copies. Never treat an arbitrary
    # directory (or a link into a user's collection) as a copied snapshot.
    relocated = set()
    for directory in _directories(CONSTANTS.ARCHIVE_DIR):
        if not re.fullmatch(r"[0-9a-fA-F]{32}|[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}", directory.name):
            continue
        if wait_for_turn:
            wait_for_turn()
        try:
            outcome = _reconcile_directory(directory, parents)
            stats[outcome] += 1
            if outcome != "Skipped":
                # The copy now lives in the normal tree. Count it once, but
                # still inspect any other folder claiming the same UUID.
                relocated.add(Path(Snapshot.objects.get(pk=uuid.UUID(directory.name)).output_dir))
        except (OSError, ValueError, KeyError, TypeError, ValidationError, IntegrityError, SnapshotMigrationError) as err:
            stats["Errors"] += 1
            print(f"[yellow]    Unresolved: {directory}: {err}[/yellow]")
    for existing in (False, True):
        if existing and scan_legacy:
            try:
                legacy_stats = scan_legacy()
                stats["Imported"] += legacy_stats.get("migrated", 0)
                stats["Errors"] += legacy_stats.get("errors", 0)
            except (OSError, ValueError, KeyError, TypeError, ValidationError, IntegrityError, SnapshotMigrationError) as err:
                stats["Errors"] += 1
                print(f"[yellow]    Unresolved legacy snapshot: {err}[/yellow]")
        # Count directories as they stream past, without walking storage again.
        label = "Checking" if existing else "Finding orphans in"
        for directory in track(capture_directories(CONSTANTS.SNAPSHOTS_DIR_NAME, reverse=reverse, rescan=True), label, unit="folders"):
            if directory in relocated or (directory.name.replace("-", "") in known) != existing:
                continue
            if wait_for_turn:
                wait_for_turn()
            try:
                outcome = _reconcile_directory(directory, parents)
                if outcome != "Skipped" and directory.exists() and directory.name.replace("-", "") in known:
                    _rescan_outputs(directory)
                stats[outcome] += 1
                if outcome not in {"Unchanged", "Skipped"} and not current_progress.get():
                    print(f"    {outcome}: {directory}")
            except (OSError, ValueError, KeyError, TypeError, ValidationError, IntegrityError, SnapshotMigrationError) as err:
                stats["Errors"] += 1
                print(f"[yellow]    Unresolved: {directory}: {err}[/yellow]")
            if sum(stats.values()) % 100 == 0 and not current_progress.get():
                print("    " + ", ".join(f"{key}: {value}" for key, value in stats.items()))
    print("    " + ", ".join(f"{key}: {value}" for key, value in stats.items()))
    _restore_parents(parents)
    if stats["Errors"]:
        raise SystemExit(1)
    return stats
