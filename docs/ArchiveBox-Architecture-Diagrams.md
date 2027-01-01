# ArchiveBox Architecture Diagrams

ArchiveBox stores the work queue in the collection database. A `Crawl` groups URLs, a `Snapshot` represents one capture of a URL, and an `ArchiveResult` records the outcome of an individual plugin hook.

## High-Level Execution Flow

The CLI, web UI, REST API and scheduled crawls all feed the same queue. [`CrawlRunner`](https://github.com/ArchiveBox/ArchiveBox/blob/dev/archivebox/workers/runner.py) creates or selects snapshots and starts them as resources become available. It runs [abx-dl](https://github.com/ArchiveBox/abx-dl) in the same process, sharing an [abxbus](https://github.com/ArchiveBox/abxbus) event bus with [ArchiveBox services](https://github.com/ArchiveBox/ArchiveBox/tree/dev/archivebox/services).

```mermaid
sequenceDiagram
    participant R as CrawlRunner
    participant D as abx-dl
    participant H as abx-plugins
    participant S as ArchiveBox services
    R->>D: InstallEvent
    Note over D: Resolve binaries<br/>via abxpkg
    R->>D: CrawlEvent
    D->>H: Crawl setup hooks
    D->>R: CrawlStartEvent
    loop Each snapshot
        R->>D: SnapshotEvent
        D->>H: Snapshot hooks
        H-->>D: JSONL records on stdout
        D-->>S: ArchiveResultEvent
        D-->>S: SnapshotCleanupEvent
        D-->>S: SnapshotCompletedEvent
    end
    D->>H: Stop background hooks
    D-->>S: CrawlCompletedEvent
```

[abxpkg](https://github.com/ArchiveBox/abxpkg) resolves or installs the binaries declared by [abx-plugins](https://github.com/ArchiveBox/abx-plugins). Hooks write files to their output directories and report records on stdout. ArchiveBox can queue URLs discovered in those outputs while the crawl is still running. Several snapshots can run concurrently within the same crawl.

## Persistent Data

```mermaid
flowchart TD
    COLLECTION["ArchiveBox collection"] --> DB[("SQLite or PostgreSQL")]
    COLLECTION --> LOCAL["archive/"]
    DB --> ROWS["Crawl, Snapshot, Process,<br/>ArchiveResult and File rows"]
    LOCAL --> SNAP["Snapshot directory"]
    SNAP --> OUTPUT["Plugin output directories"]
    SNAP --> INDEX["index.jsonl"]
    SNAP -. "Optional background upload" .-> REMOTE["Remote storage"]
```

SQLite stores the queue and metadata in `index.sqlite3` by default. A [PostgreSQL deployment](https://github.com/ArchiveBox/ArchiveBox/wiki/Production-Setup) keeps the same models in PostgreSQL. The `File` table catalogs paths, sizes and MIME types.

New snapshots use `archive/users/<username>/snapshots/YYYYMMDD/<domain>/<uuid>/`. Older collections may have timestamp-named directories. During cleanup, ArchiveBox writes the snapshot metadata and results to `index.jsonl` before sealing the database row.

With [automatic uploads](https://github.com/ArchiveBox/ArchiveBox/wiki/Setting-up-Storage) enabled, [storage workers](https://github.com/ArchiveBox/ArchiveBox/blob/dev/archivebox/storage/workers.py) copy completed captures to the configured destination. ArchiveBox reads local files first and can fetch missing files from remote storage.

## `Crawl` Queue Lifecycle

[`Crawl`](https://github.com/ArchiveBox/ArchiveBox/blob/dev/archivebox/crawls/models.py) and `Snapshot` share [`ModelWithQueue`](https://github.com/ArchiveBox/ArchiveBox/blob/dev/archivebox/workers/models.py). The runner claims a due row by moving `retry_at` forward only if its previous value still matches. A [crawl lifecycle lock](https://github.com/ArchiveBox/ArchiveBox/blob/dev/archivebox/crawls/locks.py) keeps two runners from executing the same crawl concurrently.

```mermaid
stateDiagram-v2
    [*] --> queued
    queued --> paused: Pause
    paused --> queued: Resume
    queued --> started: Begin crawl
    started --> paused: Pause
    started --> sealed: Done or cancelled
    queued --> sealed: Empty or cancelled
    paused --> sealed: Cancel
    started --> started: Work remains
    sealed --> [*]
```

On `CrawlCompletedEvent`, [`CrawlService`](https://github.com/ArchiveBox/ArchiveBox/blob/dev/archivebox/services/crawl_service.py) checks for open snapshots and pending plugin requests on sealed snapshots. If either remains, the crawl stays `started` and becomes due again.

Pausing a crawl pauses its open snapshots. Resuming queues the crawl and its paused snapshots together. Cancelling seals the crawl from any open state and schedules its remaining snapshots for sealing. Scheduled maintenance runs directly through `CrawlSchedule`.

## `Snapshot` Queue Lifecycle

[`SnapshotService`](https://github.com/ArchiveBox/ArchiveBox/blob/dev/archivebox/services/snapshot_service.py) tracks the event and lease for each capture attempt. Only the current owner can seal the [`Snapshot`](https://github.com/ArchiveBox/ArchiveBox/blob/dev/archivebox/core/models.py) on completion.

```mermaid
stateDiagram-v2
    [*] --> queued
    queued --> paused: Pause
    paused --> queued: Resume
    queued --> started: Begin capture
    started --> paused: Pause
    started --> sealed: SnapshotCompletedEvent
    queued --> sealed: Cancel or hit limit
    paused --> sealed: Cancel
    sealed --> sealed: Run selected plugins
```

During `SnapshotCleanupEvent`, abx-dl stops background hooks before ArchiveBox processes discovered URLs and finalizes the files. `SnapshotCompletedEvent` ends the attempt even if a hook failed. Check each `ArchiveResult` to see what succeeded.

Resuming a paused snapshot starts a fresh attempt. If a runner loses ownership, its replacement restarts the attempt once it can claim the work. An explicit plugin request on a sealed snapshot uses `RETRY_PLUGINS` and leaves the snapshot sealed.

## `ArchiveResult` Projection

ArchiveBox stores one result per snapshot, plugin and hook name. [`ProcessService`](https://github.com/ArchiveBox/ArchiveBox/blob/dev/archivebox/services/process_service.py) records the subprocess and marks the hook as started. [`ArchiveResultService`](https://github.com/ArchiveBox/ArchiveBox/blob/dev/archivebox/services/archive_result_service.py) saves the outcome reported by abx-dl.

```mermaid
flowchart LR
    START["ProcessStartedEvent"] --> PROC["Process · running"]
    START --> ACTIVE["ArchiveResult · started"]
    EXIT["ProcessCompletedEvent"] --> DONE["Process · exited"]
    RESULT["ArchiveResultEvent"] --> FINAL["ArchiveResult<br/>succeeded, failed,<br/>skipped or noresults"]
```

The process exit code describes how the subprocess ended. The result tells you what the hook captured. A hook can fail during preparation, so an `ArchiveResultEvent` can create a result even if the process never started. A retry updates the same row with the new attempt's timing, process, structured output, file metadata and errors.
