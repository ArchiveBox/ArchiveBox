import asyncio
import hashlib
import os
import re
from collections import ChainMap, defaultdict
from itertools import batched
from pathlib import Path

from abx_dl.output_files import guess_mimetype
from django.conf import settings
from django.db import connections, models, transaction
from django.db.models import F
from django.utils import timezone
from django.utils.encoding import repercent_broken_unicode

from archivebox.config.constants import CONSTANTS
from archivebox.core.models import ArchiveResult, Snapshot
from archivebox.misc.db import sqlite_immediate_transaction_mode
from archivebox.uuid_compat import uuid7

from .backends import valid_name


def shared_file_size(prefix, name, target, links):
    """Check both snapshots before using the size of a shared file."""
    from archivebox.core.collection_dedupe import permitted_shared_file
    from .backends import archive_storage

    # The target belongs to another snapshot, outside this S3 prefix.
    # The length of the symlink text and the size of a sibling file
    # cannot tell us the size of the saved file. Never follow a symlink
    # here, including on a filesystem backend shared by different owners.
    root = CONSTANTS.ARCHIVE_DIR
    entry = permitted_shared_file(
        root / prefix,
        root / name,
        root / target,
        storage=archive_storage(),
        links=links,
        metadata_only=True,
    )
    return entry["size"] if entry else None


def output_mimetype(name, info, *, fallback=""):
    # .ots is also an OpenDocument spreadsheet template. Only the proof
    # produced by OpenTimestamps has a known type independent of the host.
    if name.startswith("opentimestamps/") and name.endswith("/hashes.json.ots"):
        return "application/vnd.opentimestamps.ots"
    return info.get("mimetype") or fallback or guess_mimetype(name)


# Chrome's getChromeSessionArtifactPaths() is deliberately cleaned up when
# the browser exits. These are readiness signals, never proof of saved bytes.
_CHROME_SESSION_FILES = frozenset(
    f"chrome/{name}" for name in ("browser.json", "cdp_url.txt", "target_id.txt", "url.txt", "navigation.json", "chrome.pid")
)


async def discover_hook_files(snapshot_id, event, known, directories):
    """Add newly discovered side files without re-reading existing outputs."""
    from abx_dl.output_files import output_file_from_path
    from asgiref.sync import sync_to_async

    from archivebox.services.process_service import parse_event_datetime
    from .workers import local_outputs

    directory = Path(event.output_dir)
    # Don't let an interrupted write make the next completion skip a
    # directory. Publish only the entries touched by this walk after commit.
    visited = ChainMap({}, directories)

    def collect():
        # Keep this read-only while siblings can still write here. The
        # publisher owns link validation and permission changes after cleanup.
        outputs = {}
        try:
            for name, info in local_outputs(directory, directory.parent, known=known, directories=visited):
                outputs[name] = output_file_from_path(directory.parent / name, relative_to=directory, size=info.st_size)
        except FileNotFoundError:
            # Another hook removed a temporary entry while we were listing.
            # The seal pass reconciles the remaining tree after writers stop.
            pass
        return outputs

    discovered = await asyncio.to_thread(collect)
    if not discovered:
        directories.update(visited.maps[0])
        return

    def append():
        # A sibling can report a name during the directory read. Recheck
        # claims without holding the writer while inspecting other results.
        result = (
            ArchiveResult.objects.only("snapshot_id", "modified_at", "output_size", "output_files")
            .filter(
                snapshot_id=snapshot_id,
                plugin=event.plugin_name,
                hook_name=event.hook_name,
                start_ts=parse_event_datetime(event.start_ts),
                status__in=("succeeded", "failed", "noresults"),
            )
            .first()
        )
        if result is None:
            return None
        outputs = [output for name, output in discovered.items() if name not in known]
        if not outputs:
            return []
        # Another hook can share this directory. Preserve the explicit paths
        # and use the result timestamp to avoid overwriting a newer report.
        files = result.output_files if isinstance(result.output_files, dict) else result.output_file_map()
        for output in outputs:
            files.setdefault(storage_name(output.path), output.model_dump(exclude={"path"}))
        size, mimes = output_summary(files)
        if not result.safe_update({"output_files": files, "output_size": size, "output_mimetypes": mimes}, refresh=False):
            return None
        return outputs

    outputs = await sync_to_async(append)()
    if outputs is not None:
        directories.update(visited.maps[0])
        known.update(discovered)
        event.output_files.extend(outputs)


def finalize_output_files(snapshot, root, *, shared_file=None, cancelled=False):
    """Collect one final inventory for JSONL, byte accounting and File rows."""
    from abx_dl.output_files import iter_output_paths, scan_output_files

    # Every hook can run in a shared directory. Attribute only files that
    # no hook reported, once, to its most recent producer. Never promote a
    # skipped result merely because another hook in that directory succeeded.
    results = list(
        snapshot.archiveresult_set.only("process_id", "plugin", "status", "output_files", "output_size", "modified_at").order_by(
            F("end_ts").desc(nulls_last=True),
            "-pk",
        ),
    )
    owners = manifest_files((r.pk, r.plugin, r.output_files) for r in results)
    plugins = {}
    for result in results:
        if result.status in ("succeeded", "failed", "noresults"):
            plugins.setdefault(result.plugin, result.pk)

    paths = defaultdict(list)
    for path in iter_output_paths(root):
        relative = path.relative_to(root)
        if not valid_name(relative.as_posix()) or path.name.startswith(".archivebox-"):
            continue
        if path.match("*.pid"):
            path.unlink(missing_ok=True)
            continue
        # Include root-level files and process logs in the local catalog,
        # even though they are not attributed to an extractor.
        paths[relative.parts[0] if len(relative.parts) > 1 else ""].append(path)

    observed = {}
    extras = defaultdict(dict)
    file_sizes = {}
    for plugin, entries in paths.items():
        outputs = scan_output_files(
            root / plugin,
            file_paths=entries,
            containment_root=root,
            shared_file=shared_file,
            file_sizes=file_sizes,
        )
        for output in outputs:
            name = storage_name(f"{plugin}/{output.path}" if plugin else output.path)
            owner, info = owners.get(name, (None, {}))
            mime = output_mimetype(name, info, fallback=output.mimetype)
            # A stopped writer can leave partial files beside an earlier
            # successful hook's outputs. Keep those bytes in the File catalog
            # without assigning them to the last hook that finished.
            if not cancelled and owner is None and plugin in plugins:
                extras[plugins[plugin]][output.path] = {"extension": storage_name(output.extension), "mimetype": mime, "size": output.size}
            observed[name] = output.size, mime
    # The screen and URL parsers can use the primary file during capture.
    # Once writers stop, correct every reference before serializing the
    # snapshot, including files that changed without another stdout event.
    reconcile_result_files(results, observed=observed, complete=True, extras=extras)
    files, unattributed = ArchiveResult.recorded_output_sizes(results)
    Snapshot.objects.filter(pk=snapshot.pk).update(output_size=sum(files.values()) + unattributed, modified_at=timezone.now())
    return results, file_sizes


def output_summary(files):
    """Match OutputManifest's MIME order without recreating all the OutputFiles."""
    by_mime = defaultdict(int)
    total = 0
    for path, info in files.items():
        if not isinstance(info, dict):
            info = {}
        size = ArchiveResult._coerce_output_file_size(info.get("size"))
        mime = info.get("mimetype")
        # OutputManifest infers an omitted MIME but keeps an explicit blank.
        if mime is None:
            mime = guess_mimetype(path)
        total += size
        if mime:
            by_mime[mime] += size
    return total, ",".join(sorted(by_mime, key=lambda mime: (-by_mime[mime], mime)))


def reconcile_result_files(results, *, root=None, observed=None, complete=False, extras=None):
    """Reconcile reported references, never add files from another hook."""
    from abx_plugins.plugins.base.filesystem import resolve_contained_file

    # At seal a listener may have reported a file while another hook was
    # still writing it. Only stat shared paths, once, after cleanup. Backfill
    # already has verified sizes from its walk, including single-owner files.
    if observed is None:
        assert root is not None
        shared = set()
        files = manifest_files(((r.pk, r.plugin, r.output_files) for r in results), shared=shared)
        observed = {}
        for name in shared | (_CHROME_SESSION_FILES & files.keys()):
            _, info = files[name]
            try:
                with resolve_contained_file(root, name) as (_, stat):
                    observed[name] = (stat.st_size, output_mimetype(name, info))
            except (FileNotFoundError, NotADirectoryError, ValueError):
                # A missing local copy is not evidence of a zero-byte file.
                continue

    changed = False
    for result in results:
        files = result.output_files
        if not isinstance(files, dict):
            continue
        added = extras.get(result.pk) if extras else None
        if added:
            # wget can truncate a multibyte filename. PostgreSQL jsonb rejects
            # the surrogate escapes that preserve the native bytes on disk.
            files.update((storage_name(key), info) for key, info in added.items())
        dirty = bool(added)
        removed = []
        for key, info in files.items():
            if not isinstance(info, dict) or info.get("is_dir") or info.get("mimetype") == "inode/directory":
                continue
            if isinstance(info.get("upload"), dict) and info["upload"].get("complete") is False:
                continue
            name = result.output_file_path(key, output_file_map=files)
            if not name:
                continue
            if name in observed:
                size, mime = observed[name]
            elif name in _CHROME_SESSION_FILES and (root is not None or complete):
                # Drop only session markers that cleanup actually removed.
                # Missing archived data must remain recoverable from a peer.
                removed.append(key)
                continue
            elif root is not None:
                size, mime = info.get("size"), output_mimetype(name, info)
            else:
                continue
            if size is not None and size != info.get("size"):
                info["size"] = size
                dirty = True
            if mime and mime != info.get("mimetype"):
                info["mimetype"] = mime
                dirty = True
        if dirty or removed:
            for key in removed:
                del files[key]
            size, mimes = output_summary(files)
            # A new capture can supersede a slow filesystem walk. Never
            # replace its metadata or apply a size delta per shared reference.
            if (
                not ArchiveResult.objects.using(result._state.db)
                .filter(pk=result.pk, modified_at=result.modified_at)
                .update(
                    output_files=files,
                    output_size=size,
                    output_mimetypes=mimes,
                    modified_at=timezone.now(),
                )
            ):
                raise OSError(f"ArchiveResult {result.pk} changed during file reconciliation")
            result.output_size = size
            changed = True
    return changed


def storage_name(name):
    """Keep native bytes local and expose a UTF-8 name to the catalog and bucket."""
    if name.isascii():
        return name
    try:
        name.encode()
        return name
    except UnicodeEncodeError:
        # Older wget versions/configurations shorten filenames by bytes.
        # Escape only affected components. Preserve real percent signs there
        # so two different byte sequences never collapse onto the same key.
        parts = name.split("/")
        for index, part in enumerate(parts):
            try:
                part.encode()
            except UnicodeEncodeError:
                raw = os.fsencode(part)
                escaped = repercent_broken_unicode(raw.replace(b"%", b"%25"))
                # A peer must be able to restore the file even if escaping
                # pushed one component past the filesystem's byte limit.
                parts[index] = escaped.decode() if len(escaped) <= 255 else hashlib.sha256(raw).hexdigest()
        return "/".join(parts)


def manifest_files(results, *, shared=None):
    """Resolve DB manifests even when there is no local directory or File catalog."""
    files = {}
    for result_id, plugin, raw in results:
        # Current manifests already have the mapping shape. Re-validating millions
        # of entries with pydantic is only necessary for older encodings.
        manifest = raw if isinstance(raw, dict) else ArchiveResult._normalize_output_files(raw)
        for key, info in manifest.items():
            if not isinstance(info, dict):
                info = manifest[key] = {}
            name = ArchiveResult._resolve_output_file_path(plugin, key, manifest)
            if name and valid_name(name) and not info.get("is_dir") and info.get("mimetype") != "inode/directory":
                if isinstance(info.get("upload"), dict) and info["upload"].get("complete") is False:
                    continue
                if name not in files:
                    files[name] = result_id, info
                    continue
                if shared is not None:
                    shared.add(name)
                # Owner precedence and MIME evidence are independent. A late
                # report with no MIME must not erase an explicit earlier type.
                owner, previous = files[name]
                if not previous.get("mimetype") and info.get("mimetype"):
                    files[name] = owner, info

    return files


def file_processes(results):
    # Results arrive newest first. Prefer the producer in the file's own
    # directory to a consumer referencing it from another plugin. Unreported
    # side files can still be attributed without inventing an ArchiveResult.
    processes = {}
    for result in results:
        # An identified hook with no process (e.g. a portable import)
        # must not borrow another invocation from the same directory.
        processes[result.pk] = (result.plugin, result.process_id)
        if result.process_id:
            processes.setdefault(result.plugin, result.process_id)
    return processes


def file_process_id(processes, relative, owner):
    plugin, _, _ = relative.partition("/")
    result_plugin, process = processes.get(owner, (None, None))
    if result_plugin != plugin:
        return processes.get(plugin, process)
    return process


def backfill_file_processes(rows, missing):
    # Fill the nullable FK during the existing reconciliation, keeping old
    # IDs and stronger at-write attribution. One capture can have thousands
    # of responses belonging to a single invocation, so group the writes.
    for process_id, paths in missing.items():
        for batch in batched(paths, 500):
            rows.filter(process_id__isnull=True, path__in=batch).update(process_id=process_id)


def file_record(snapshot_id, path, relative, size, owners, processes):
    owner, info = owners.get(relative, (None, {}))
    return {
        "snapshot_id": snapshot_id,
        "archiveresult_id": owner,
        "process_id": file_process_id(processes, relative, owner),
        "path": path,
        "size": size,
        "mimetype": output_mimetype(relative, info),
    }


def snapshot_roots(snapshot):
    """Only migration needs the historical spellings, even on a cold peer."""
    from uuid import UUID

    root = snapshot.get_storage_path_for_version(snapshot._fs_current_version())
    if not valid_name(root.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()):
        raise ValueError(f"Invalid snapshot path for {snapshot.pk}")
    paths = (root, root.with_name(str(UUID(str(snapshot.pk)))))
    if snapshot.timestamp and snapshot.timestamp.replace(".", "", 1).isdigit():
        return *paths, CONSTANTS.ARCHIVE_DIR / snapshot.timestamp
    return paths


def migrate_local(snapshot, *, automatic=False):
    """Verify and upgrade the local tree without consulting remote storage."""
    root, *old = snapshot_roots(snapshot)
    base = CONSTANTS.ARCHIVE_DIR
    for path in (root, *old):
        if not valid_name(path.relative_to(base).as_posix()) or path.parent.resolve() != base.resolve() / path.parent.relative_to(base):
            raise ValueError(f"Invalid snapshot directory for {snapshot.pk}")
    if root.is_symlink():
        raise ValueError(f"Unexpected snapshot symlink: {root}")
    sources = [path for path in old if path.is_dir() and not path.is_symlink()]
    if sources or snapshot.fs_migration_needed and root.is_dir():
        # A peer may have cached just a preview. Feeding that directory into
        # the layout converter would manufacture a manifest from database rows.
        manifests = (path / name for path in (root, *sources) for name in (CONSTANTS.JSONL_INDEX_FILENAME, CONSTANTS.JSON_INDEX_FILENAME))
        if not any(path.is_file() and not path.is_symlink() and path.stat().st_size for path in manifests):
            if automatic:
                return None
            raise FileNotFoundError(f"Missing local index.jsonl for {snapshot.pk}")
    for source in sources:
        snapshot.migrate_filesystem_to_current_version(source_dir=source)
    if root.is_dir():
        if snapshot.fs_migration_needed:
            snapshot.migrate_filesystem_to_current_version(source_dir=root)
        elif not (root / CONSTANTS.JSONL_INDEX_FILENAME).exists():
            snapshot.convert_index_json_to_jsonl(output_dir=root)
    return root


def saved_hashes(root, *, upload_results=None):
    """Reuse the hook's inventory without walking or opening the payloads."""
    from archivebox.core.collection_dedupe import inventory

    report = root / "hashes/hashes.json"
    try:
        info = report.stat()
        cutoff = info.st_mtime_ns
        if upload_results is not None:
            # An upload receipt can authorize eviction. Require a completed
            # local run and a verified marker, not just an imported manifest.
            run = next((r for r in upload_results if r.plugin == "hashes"), None)
            if os.name != "posix" or not run or run.status != "succeeded" or not run.start_ts or not run.end_ts:
                return
            cutoff = int(run.start_ts.timestamp() * 1e9)
            end = int(run.end_ts.timestamp() * 1e9)
            marker = report.with_suffix(".sha256").stat()
            if not (cutoff <= info.st_ctime_ns <= end and cutoff <= marker.st_ctime_ns <= end):
                return
        hashes = inventory(root)
    except (OSError, ValueError, TypeError):
        # A missing or damaged optional report must never block a seal.
        return

    for name, meta in hashes.items():
        digest = meta.get("hash")
        if isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest) and digest != "0" * 64 and not meta.get("is_dir"):
            yield name, (meta.get("size"), cutoff, digest)


def snapshot_files(snapshot, results, *, registered=(), missing_indexes=None, owners=None, observed=None, processes=None, file_sizes=None):
    """Only bytes in the current layout establish presence. Hooks supply ownership."""
    from .workers import local_outputs

    root = snapshot.get_storage_path_for_version(snapshot._fs_current_version())
    base = CONSTANTS.ARCHIVE_DIR
    prefix = root.relative_to(base).as_posix()
    if not valid_name(prefix) or root.resolve() != base.resolve() / prefix:
        raise ValueError(f"Invalid snapshot directory for {snapshot.pk}")

    files = manifest_files(results)
    index = CONSTANTS.JSONL_INDEX_FILENAME
    key = f"{prefix}/{index}"
    files.pop(index, None)
    manifest = root / index
    size = manifest.stat().st_size if manifest.is_file() and not manifest.is_symlink() else 0
    # Only the root manifest proves this tree belongs in the catalog.
    # A late writer on a peer can reuse the producer's registered root.
    if snapshot.fs_migration_needed or (not size and key not in registered):
        if missing_indexes is not None:
            missing_indexes.append(snapshot.pk)
            return
        raise FileNotFoundError(f"Snapshot {snapshot.pk} has no registered or local {index} in the current layout")

    if size:
        from archivebox.misc.progress import observe_layout

        observe_layout("Disk", snapshot.fs_version)
    if owners is not None:
        # The publisher already walks the tree. It needs the same validation
        # but must register the root only after the bulk upload succeeds.
        owners.update(files)
        return
    if size:
        yield {"path": key, "snapshot_id": snapshot.pk, "archiveresult_id": None, "size": size, "mimetype": guess_mimetype(index)}
    if not root.is_dir():
        return
    # Publication has already validated every directory entry. Only
    # explicit backfill and import need to enumerate an existing archive.
    if file_sizes is None:
        entries = ((name, stat.st_size) for name, stat in local_outputs(root, base))
    else:
        entries = ((path.relative_to(base).as_posix(), length) for path, length in file_sizes.items())
    for name, length in entries:
        if name == key:
            continue
        # Look up the producing result by the same name used in its manifest.
        name = storage_name(name)
        relative = name[len(prefix) + 1 :]
        fields = file_record(snapshot.pk, name, relative, length, files, processes or {})
        if observed is not None and fields["archiveresult_id"] is not None:
            observed[relative] = (length, fields["mimetype"])
        yield fields


def register_local_snapshot(snapshot, *, inventory=None):
    from .models import File

    # A remote catalog currently doubles as the upload receipt. The storage
    # worker registers those files after the PUT, never before it.
    if "archive_remote" not in settings.STORAGES:
        register_snapshots([snapshot], ArchiveResult, File, snapshot._state.db, inventory=inventory)


def register_snapshots(
    snapshots,
    result_model,
    file_model,
    using,
    *,
    known=None,
    missing_indexes=None,
    owners=None,
    processes=None,
    upload_hashes=None,
    inventory=None,
):
    """Register a page and return the snapshot IDs already in the catalog."""
    ids = [snapshot.pk for snapshot in snapshots]
    results = defaultdict(list)
    rows = result_model.objects.using(using).filter(snapshot_id__in=ids).order_by(F("end_ts").desc(nulls_last=True), "-pk")
    catalog = file_model.objects.using(using).filter(snapshot_id__in=ids)
    existing = defaultdict(dict)
    if known is not None and (len(ids) != 1 or known):
        raise ValueError("Expected one snapshot and an empty upload catalog")

    unattributed = set()
    previous_owners = {}

    def read_catalog():
        # The upload worker already gets producer IDs from the result batch.
        # Don't select another UUID per remote object just to test for NULL.
        if owners is not None:
            for name, size, mime in catalog.values_list("path", "size", "mimetype"):
                yield name, (size, mime)
            return
        if inventory is not None:
            # Only the final local capture inventory can supersede an old
            # producer. Imports and remote caches can be incomplete.
            for name, size, mime, result, process in catalog.values_list("path", "size", "mimetype", "archiveresult_id", "process_id"):
                previous_owners[name] = (result, process)
                yield name, (size, mime)
            return
        for name, size, mime, missing_process in catalog.values_list("path", "size", "mimetype", models.Q(process_id__isnull=True)):
            if missing_process:
                unattributed.add(name)
            yield name, (size, mime)

    file_sizes = None
    if len(ids) == 1:
        # An upload consumes both projections in full. Avoid PostgreSQL's
        # DECLARE/FETCH/CLOSE round trips and sending the same UUID per file.
        pk = ids[0]
        if inventory is not None:
            # Local publication just reconciled these same results. Avoid
            # fetching and decoding every response manifest again.
            results[pk], file_sizes = inventory
        else:
            timing = ("start_ts", "end_ts", "status") if upload_hashes is not None else ()
            results[pk] = list(rows.only("pk", "plugin", "output_files", "modified_at", "process_id", *timing))
        # Uploads need sizes and MIME types to update metadata after successful
        # PUTs. Reuse this projection when a preview or previous attempt already
        # registered the whole snapshot, including on repeated conflicts.
        if known is None:
            paths = dict(read_catalog())
        else:
            known.update(read_catalog())
            paths = known
        if paths:
            existing[pk] = paths
    else:
        # Stream backfill pages so the ORM does not cache a second copy.
        for result in rows.only("snapshot_id", "plugin", "output_files", "modified_at", "process_id").iterator():
            results[result.snapshot_id].append(result)
        for snapshot_id, name, size, mime, missing_process in catalog.values_list(
            "snapshot_id",
            "path",
            "size",
            "mimetype",
            models.Q(process_id__isnull=True),
        ).iterator():
            if missing_process:
                unattributed.add(name)
            existing[snapshot_id][name] = (size, mime)

    # The upload worker needs the state before publishing rows, including
    # registrations by a different machine. Reuse this batch lookup.
    registered = set(existing)

    def missing():
        for snapshot in snapshots:
            paths = existing[snapshot.pk]
            root = snapshot.get_storage_path_for_version(snapshot._fs_current_version())
            prefix = root.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix() + "/"
            if paths:
                if not snapshot.fs_migration_needed and any(not path.startswith(prefix) for path in paths):
                    from .workers import local_outputs

                    verified = {storage_name(name) for name, _ in local_outputs(root, CONSTANTS.ARCHIVE_DIR)} if root.is_dir() else set()
                    move_file_rows(snapshot, verified)
                    paths = {
                        name: (size, mime)
                        for name, size, mime in catalog.filter(snapshot_id=snapshot.pk).values_list("path", "size", "mimetype")
                    }
            reports = results.pop(snapshot.pk, ())
            if upload_hashes is not None:
                upload_hashes.update(saved_hashes(root, upload_results=reports))
            producers = file_processes(reports)
            if processes is not None:
                processes.update(producers)
            observed = {}
            missing_processes = defaultdict(list)
            replacements = defaultdict(list)
            for fields in snapshot_files(
                snapshot,
                ((r.pk, r.plugin, r.output_files) for r in reports),
                registered=paths,
                missing_indexes=missing_indexes,
                owners=owners,
                observed=observed if file_sizes is None else None,
                file_sizes=file_sizes,
                processes=producers,
            ):
                previous = paths.get(fields["path"])
                prior = previous_owners.pop(fields["path"], None)
                if prior and fields.get("process_id"):
                    owner = (fields["archiveresult_id"], fields["process_id"])
                    if prior != owner:
                        replacements[owner].append(fields["path"])
                if fields.get("process_id") and fields["path"] in unattributed:
                    missing_processes[fields["process_id"]].append(fields["path"])
                if previous is None:
                    yield fields
                elif previous != (fields["size"], fields["mimetype"]):
                    # A local cache may be incomplete. In that case only
                    # remote rescan or a successful PUT can prove a change.
                    if "archive_remote" in settings.STORAGES:
                        if fields["archiveresult_id"]:
                            observed.pop(fields["path"].removeprefix(prefix), None)
                        continue
                    catalog.filter(snapshot=snapshot, path=fields["path"], size=previous[0], mimetype=previous[1]).update(
                        size=fields["size"],
                        mimetype=fields["mimetype"],
                    )
            if missing_processes:
                backfill_file_processes(catalog.filter(snapshot=snapshot), missing_processes)
            # A rerun can write the same number of bytes from a new process.
            # Group its files by producer, regardless of metadata changes.
            for (result, process), names in replacements.items():
                for batch in batched(names, 500):
                    catalog.filter(path__in=batch).update(archiveresult_id=result, process_id=process)
            # A late local write or an unreadable directory can be absent
            # from the walk. Only retire confirmed missing paths.
            stale = []
            for name in previous_owners:
                if name.startswith(prefix) and valid_name(name):
                    try:
                        (CONSTANTS.ARCHIVE_DIR / name).lstat()
                    except (FileNotFoundError, NotADirectoryError):
                        stale.append(name)
            for batch in batched(stale, 500):
                catalog.filter(path__in=batch).delete()
            if observed and reconcile_result_files(reports, observed=observed, complete="archive_remote" not in settings.STORAGES):
                ArchiveResult.refresh_snapshot_output_sizes({snapshot.pk})

    # Keep archive I/O outside transactions, even on a cold remote mount.
    seen = set()
    for batch in batched(missing(), 1000):
        # Later batches see our own inserts. Only the first locked observation
        # of each snapshot can classify it as an existing remote prefix.
        registered.update(register_files(batch, file_model, using) - seen)
        seen.update(item["snapshot_id"] for item in batch)
    if seen and known is not None:
        # The locked insert can find a concurrent backfill or a deleted owner.
        # Only the database can say which rows actually survived that race.
        known.clear()
        known.update(read_catalog())
    return registered


def register_files(batch, file_model, using):
    """Serialize manifest and late-file inserts under the same snapshot lock."""
    if not batch:
        return set()
    ids = {item["snapshot_id"] for item in batch}
    manager = file_model.objects.using(using)
    with sqlite_immediate_transaction_mode(using), transaction.atomic(using=using):
        live = set(
            Snapshot.objects.using(using)
            .select_for_update()
            .filter(pk__in=ids, fs_version=Snapshot._fs_current_version())
            .order_by("pk")
            .values_list("pk", flat=True),
        )
        # The scan deliberately runs outside the transaction. Retention can
        # remove one snapshot without invalidating the rest of the page.
        if live != ids:
            batch = [item for item in batch if item["snapshot_id"] in live]
            if not batch:
                return set()
        rows = manager.filter(snapshot_id__in=live)
        # A concurrent rescan may have found different keys in this prefix.
        registered = set(rows.order_by().values_list("snapshot_id", flat=True).distinct())
        paths = {item["path"] for item in batch}
        present = set(rows.filter(path__in=paths).values_list("snapshot_id", "path")) if registered else set()
        fresh = [item for item in batch if (item["snapshot_id"], item["path"]) not in present]
        # A plugin result can disappear independently of its snapshot.
        # Check only owners of new rows in one query for the whole batch.
        owners = {item["archiveresult_id"] for item in fresh if item["archiveresult_id"] is not None}
        if owners:
            live_owners = set(
                ArchiveResult.objects.using(using).select_for_update().filter(pk__in=owners).order_by("pk").values_list("pk", flat=True),
            )
            if live_owners != owners:
                fresh = [item for item in fresh if item["archiveresult_id"] is None or item["archiveresult_id"] in live_owners]
        if fresh:
            insert_files(manager, file_model, using, fresh)
    return registered


def insert_files(manager, file_model, using, batch):
    connection = connections[using]
    if connection.vendor != "sqlite":
        manager.bulk_create([file_model(**fields) for fields in batch])
        return
    # Collections with millions of outputs spend most of an SQLite import
    # constructing FieldFile descriptors. These are already stored names,
    # so bind the same values directly without allocating model instances.
    rows = [
        (
            uuid7().hex,
            item["path"],
            item["mimetype"],
            item["size"],
            item["snapshot_id"].hex,
            item["archiveresult_id"].hex if item["archiveresult_id"] else None,
            item["process_id"].hex if item.get("process_id") else None,
        )
        for item in batch
    ]
    with connection.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO storage_file (id, path, mimetype, size, snapshot_id, archiveresult_id, process_id) VALUES (%s,%s,%s,%s,%s,%s,%s)",
            rows,
        )


def move_file_rows(snapshot, verified, *, claim=None):
    """Keep the original File identity when a verified object changes paths."""
    from .models import File
    from .workers import settled

    current, *old = (root.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix() + "/" for root in snapshot_roots(snapshot))
    rows = File.objects.filter(snapshot=snapshot)
    for prefix in old:
        stale = rows.filter(path__startswith=prefix).values_list("pk", "path")
        moves = [
            (pk, current + name[len(prefix) :])
            for pk, name in stale
            if name.startswith(prefix) and current + name[len(prefix) :] in verified
        ]
        for batch in batched(moves, 500):
            with sqlite_immediate_transaction_mode(rows.db), transaction.atomic(using=rows.db):
                if not settled(type(snapshot)).select_for_update().filter(
                    pk=snapshot.pk,
                    modified_at=snapshot.modified_at,
                    fs_version=snapshot.fs_version,
                ).exists() or (claim is not None and claim.is_set()):
                    raise OSError(f"Snapshot {snapshot.pk} changed during migration")
                present = set(rows.filter(path__in=[name for _, name in batch]).values_list("path", flat=True))
                # Only merge old references after their destination exists.
                # A concurrent pass may have already moved the same row.
                legacy = rows.filter(pk__in=[pk for pk, _ in batch], path__startswith=prefix)
                duplicates = [pk for pk, name in batch if name in present]
                if duplicates:
                    legacy.filter(pk__in=duplicates).delete()
                from django.db.models import Value
                from django.db.models.functions import Concat, Substr

                legacy.update(path=Concat(Value(current), Substr("path", len(prefix) + 1), output_field=models.TextField()))
