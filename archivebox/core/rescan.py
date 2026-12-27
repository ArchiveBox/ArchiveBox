"""Explicit discovery of portable snapshots; no checkpoint or default tree walk."""

import json
import os
import re
import uuid
from collections import Counter
from itertools import groupby
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from rich import print

from archivebox.config import CONSTANTS
from archivebox.config.common import SENSITIVE_CONFIG_VALUE_REDACTED
from archivebox.core.models import ArchiveResult, Snapshot, SnapshotMigrationError
from archivebox.crawls.models import Crawl
from archivebox.misc.util import parse_date
from archivebox.misc.progress import current_progress, track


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


def capture_directories(kind, reverse=False):
    dates = []
    for user in _directories(CONSTANTS.USERS_DIR):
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


def _reconcile_directory(directory: Path, parents=None) -> str:
    loose = directory.parent == CONSTANTS.ARCHIVE_DIR
    snapshot_id = uuid.UUID(directory.name)
    snapshot = Snapshot.objects.select_related("crawl__created_by").filter(pk=snapshot_id).first()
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
    index = directory / CONSTANTS.JSONL_INDEX_FILENAME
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
    if record.get("status") != "sealed":
        raise ValueError("snapshot is not sealed; finish the source capture first")
    version = record.get("fs_version")
    if version not in {Snapshot._fs_current_version(), *Snapshot._FS_VERSION_MIGRATION_PATHS} and not re.fullmatch(
        Snapshot._FS_TIMESTAMP_VERSION,
        str(version),
    ):
        raise ValueError("unsupported filesystem version")
    from archivebox.misc.progress import observe_layout

    observe_layout("Disk", version)
    crawl_id = uuid.UUID(record["crawl_id"])
    crawl_records = [item for item in records if item.get("type") == "Crawl" and uuid.UUID(item["id"]) == crawl_id]
    crawl_record = crawl_records[0] if crawl_records else {}
    owner = (record.get("created_by_username") or crawl_record.get("created_by")) if loose else directory.parents[3].name
    if not isinstance(owner, str) or not owner or owner in (".", "..") or "/" in owner or "\\" in owner:
        raise ValueError("invalid snapshot owner")
    if record.get("created_by_username", owner) != owner or crawl_record.get("created_by", owner) != owner:
        raise ValueError("crawl owner conflicts with directory path")
    crawl = Crawl.objects.select_related("created_by").filter(pk=crawl_id).first()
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
        raise ValueError("existing snapshot has a different storage path")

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

    imported = snapshot is None
    if imported:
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
        snapshot = Snapshot.create_from_directory(directory, crawl=crawl, preserve_identity=True)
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
    if imported or pending:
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
        for directory in track(capture_directories(CONSTANTS.SNAPSHOTS_DIR_NAME, reverse=reverse), label, unit="folders"):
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
    # Discovery order is independent of link order. Only link within the
    # original crawl and leave the export intact when a parent is absent.
    for child_id, (crawl_id, parent_id) in parents.items():
        if Snapshot.objects.filter(pk=parent_id, crawl_id=crawl_id).exists():
            Snapshot.objects.filter(pk=child_id, crawl_id=crawl_id, parent_snapshot__isnull=True).update(parent_snapshot_id=parent_id)
    if stats["Errors"]:
        raise SystemExit(1)
    return stats
