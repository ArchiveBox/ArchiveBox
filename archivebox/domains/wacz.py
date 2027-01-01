"""Package existing recordings using Webrecorder's nested WACZ format.

This is the same ``multi-wacz-package`` profile emitted by Browsertrix:
https://github.com/webrecorder/browsertrix/blob/main/backend/btrixcloud/storages.py
ReplayWeb.page resolves URLs across the children without changing their WARCs,
indexes, signatures, or recorded response bytes.
"""

import hashlib
import json
import os
import struct
import time
import zipfile
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO
from urllib.parse import urlsplit


def write_site_wacz(
    output: BinaryIO,
    recordings: Iterable[Path],
    *,
    title: str,
    main_url: str,
    progress: Callable[[dict], None] | None = None,
    max_bytes: int = 0,
    remaining: list | None = None,
    snapshot_ids: dict | None = None,
    recording_urls: dict[Path, str] | None = None,
) -> int:
    """Write one portable WACZ and return its recording count.

    The caller selects recordings from the authorized snapshots. Only existing,
    finalized WACZ files are accepted; a missing recording is never synthesized
    from HTML. Sources are streamed into stored ZIP members so the viewer can use
    byte ranges, with memory bounded independently of archive size.
    """
    paths = []
    seen = set()
    total_bytes = 0
    skipped = 0
    package = {
        "profile": "multi-wacz-package",
        "title": title,
        "mainPageUrl": main_url,
        "created": datetime.now(UTC).isoformat(),
        "software": "ArchiveBox",
        "resources": [],
    }

    automatic_urls = recording_urls if not main_url else None
    main_url_bytes = 0
    if automatic_urls is not None:
        # Select only from admitted recordings, including on continuation parts.
        del package["mainPageUrl"]

    def member_overhead(name):
        # Reserve both ZIP headers, maximum ZIP64 extras, and a streaming data
        # descriptor. The actual ZIP can cross the 2 GiB ZIP64 boundary even
        # when each recording is small. Whole recordings must remain intact.
        return 30 + 46 + 2 * len(name.encode("utf-8")) + 20 + 28 + 24

    digest_bytes = json.dumps({"path": "datapackage.json", "hash": "sha256:" + "0" * 64}).encode("utf-8")
    estimated_bytes = (
        22
        + 76
        + member_overhead("datapackage.json")
        + member_overhead("datapackage-digest.json")
        + len(json.dumps(package, ensure_ascii=False).encode("utf-8"))
        + len(digest_bytes)
    )
    if max_bytes and estimated_bytes > max_bytes:
        raise ValueError(f"Export exceeds the {max_bytes} bytes limit.")
    for path in recordings:
        path = Path(path).resolve()
        if path in seen:
            continue
        seen.add(path)
        size = path.stat().st_size
        name = f"recordings/{len(paths):06d}.wacz"
        resource = {"name": name, "path": name, "hash": "sha256:" + "0" * 64, "bytes": size}
        # SHA256 text has a fixed length, so metadata can be budgeted before
        # reading gigabytes of source data. Include the UT extra in both headers
        # and JSON separators, then continue past large files to fill free space.
        additional_bytes = size + member_overhead(name) + 18 + len(json.dumps(resource).encode("utf-8")) + (2 if paths else 0)
        candidate_url = automatic_urls.get(path, "") if automatic_urls is not None else ""
        url_bytes = main_url_bytes
        if candidate_url and (not main_url or (urlsplit(candidate_url).path in {"", "/"} and urlsplit(main_url).path not in {"", "/"})):
            # The one-field object's braces balance the added comma and space.
            url_bytes = len(json.dumps({"mainPageUrl": candidate_url}, ensure_ascii=False).encode("utf-8"))
            if max_bytes and estimated_bytes + additional_bytes + url_bytes - main_url_bytes > max_bytes:
                # An optional URL should not displace a complete recording.
                candidate_url = ""
                url_bytes = main_url_bytes
        else:
            candidate_url = ""
        if max_bytes and estimated_bytes + additional_bytes + url_bytes - main_url_bytes > max_bytes:
            if remaining is not None:
                remaining.append(str(path))
            else:
                skipped += 1
            continue
        estimated_bytes += additional_bytes + url_bytes - main_url_bytes
        if candidate_url:
            package["mainPageUrl"] = main_url = candidate_url
            main_url_bytes = url_bytes
        total_bytes += size
        paths.append(path)
        package["resources"].append(resource)
    if not paths:
        if skipped or remaining:
            raise ValueError(f"Export exceeds the {max_bytes} bytes limit: no complete WACZ recording fits.")
        raise ValueError("No WACZ recordings are available. Capture pages with a WACZ recorder enabled first.")
    copied_bytes = 0
    reported_at = 0.0
    resources = package["resources"]
    # Several saved WACZ files may belong to one snapshot. Count snapshots for
    # the UI without changing the archive's file-level copying and byte budget.
    total_snapshots = len({snapshot_ids[path] for path in paths}) if snapshot_ids is not None else 0
    remaining_snapshots = len({snapshot_ids[Path(path)] for path in remaining or []}) if snapshot_ids is not None else 0

    def report(completed: int, force: bool = False):
        nonlocal reported_at
        now = time.monotonic()
        if progress is not None and (force or now - reported_at >= 1):
            progress(
                {
                    "bytes": copied_bytes,
                    "total_bytes": total_bytes,
                    "recordings": completed,
                    "total_recordings": len(paths),
                    **({"skipped_recordings": skipped} if skipped else {}),
                    **({"remaining": len(remaining)} if remaining is not None else {}),
                    **(
                        {
                            "snapshots": total_snapshots - len({snapshot_ids[path] for path in paths[completed:]}),
                            "total_snapshots": total_snapshots,
                            "remaining_snapshots": remaining_snapshots,
                        }
                        if snapshot_ids is not None
                        else {}
                    ),
                },
            )
            reported_at = now

    report(0, force=True)
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as bundle:
        for index, path in enumerate(paths):
            # Check the central directory and metadata before including a file.
            # Opening the same file for validation and copying also avoids a
            # recorder replacing the pathname between those two operations.
            with path.open("rb") as source:
                with zipfile.ZipFile(source) as recording:
                    recording_package = json.loads(recording.read("datapackage.json"))
                    if not recording_package.get("resources"):
                        raise ValueError(f"WACZ has no recorded resources: {path.name}")
                source.seek(0)
                name = f"recordings/{index:06d}.wacz"
                digest = hashlib.sha256()
                size = 0
                # Supply the known size so zipfile chooses ZIP64 only when
                # needed. Forced ZIP64 on a small member adds a local-header
                # extra field absent from its central directory; wabac's
                # range-reader then calculates the wrong nested ZIP offset.
                info = zipfile.ZipInfo(name)
                source_stat = os.fstat(source.fileno())
                info.file_size = source_stat.st_size
                if info.file_size != resources[index]["bytes"]:
                    raise ValueError(f"WACZ recording changed during export: {path.name}")
                # Standard extended modification time also keeps a central
                # extra field at zipfile's conservative ZIP64 size boundary,
                # where a local ZIP64 field may precede a 32-bit central size.
                info.extra = struct.pack("<HHBI", 0x5455, 5, 1, max(0, min(int(source_stat.st_mtime), 0xFFFFFFFF)))
                with bundle.open(info, "w") as member:
                    while chunk := source.read(1024 * 1024):
                        # A changing source would invalidate both the reserved
                        # ZIP budget and record offsets; never truncate it.
                        if size + len(chunk) > info.file_size:
                            raise ValueError(f"WACZ recording changed during export: {path.name}")
                        member.write(chunk)
                        digest.update(chunk)
                        size += len(chunk)
                        copied_bytes += len(chunk)
                        report(index)
                if size != resources[index]["bytes"]:
                    raise ValueError(f"WACZ recording changed during export: {path.name}")
                resources[index]["hash"] = f"sha256:{digest.hexdigest()}"
                report(index + 1, force=True)

        package_bytes = json.dumps(
            package,
            ensure_ascii=False,
        ).encode("utf-8")
        bundle.writestr("datapackage.json", package_bytes)
        bundle.writestr(
            "datapackage-digest.json",
            json.dumps({"path": "datapackage.json", "hash": f"sha256:{hashlib.sha256(package_bytes).hexdigest()}"}),
        )
    return len(resources)
