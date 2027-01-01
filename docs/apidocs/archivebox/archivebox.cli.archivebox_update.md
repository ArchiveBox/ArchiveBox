# {py:mod}`archivebox.cli.archivebox_update`

```{py:module} archivebox.cli.archivebox_update
```

```{autodoc2-docstring} archivebox.cli.archivebox_update
:allowtitles:
```

## Module Contents

### Functions

````{list-table}
:class: autosummary longtable
:align: left

* - {py:obj}`_get_snapshot_crawl <archivebox.cli.archivebox_update._get_snapshot_crawl>`
  - ```{autodoc2-docstring} archivebox.cli.archivebox_update._get_snapshot_crawl
    :summary:
    ```
* - {py:obj}`_build_filtered_snapshots_queryset <archivebox.cli.archivebox_update._build_filtered_snapshots_queryset>`
  - ```{autodoc2-docstring} archivebox.cli.archivebox_update._build_filtered_snapshots_queryset
    :summary:
    ```
* - {py:obj}`run_scheduled_maintenance <archivebox.cli.archivebox_update.run_scheduled_maintenance>`
  - ```{autodoc2-docstring} archivebox.cli.archivebox_update.run_scheduled_maintenance
    :summary:
    ```
* - {py:obj}`update <archivebox.cli.archivebox_update.update>`
  - ```{autodoc2-docstring} archivebox.cli.archivebox_update.update
    :summary:
    ```
* - {py:obj}`drain_old_archive_dirs <archivebox.cli.archivebox_update.drain_old_archive_dirs>`
  - ```{autodoc2-docstring} archivebox.cli.archivebox_update.drain_old_archive_dirs
    :summary:
    ```
* - {py:obj}`process_all_db_snapshots <archivebox.cli.archivebox_update.process_all_db_snapshots>`
  - ```{autodoc2-docstring} archivebox.cli.archivebox_update.process_all_db_snapshots
    :summary:
    ```
* - {py:obj}`process_filtered_snapshots <archivebox.cli.archivebox_update.process_filtered_snapshots>`
  - ```{autodoc2-docstring} archivebox.cli.archivebox_update.process_filtered_snapshots
    :summary:
    ```
* - {py:obj}`print_stats <archivebox.cli.archivebox_update.print_stats>`
  - ```{autodoc2-docstring} archivebox.cli.archivebox_update.print_stats
    :summary:
    ```
* - {py:obj}`main <archivebox.cli.archivebox_update.main>`
  - ```{autodoc2-docstring} archivebox.cli.archivebox_update.main
    :summary:
    ```
* - {py:obj}`register_update_jobs <archivebox.cli.archivebox_update.register_update_jobs>`
  - ```{autodoc2-docstring} archivebox.cli.archivebox_update.register_update_jobs
    :summary:
    ```
````

### Data

````{list-table}
:class: autosummary longtable
:align: left

* - {py:obj}`job_flags <archivebox.cli.archivebox_update.job_flags>`
  - ```{autodoc2-docstring} archivebox.cli.archivebox_update.job_flags
    :summary:
    ```
````

### API

````{py:function} _get_snapshot_crawl(snapshot: archivebox.core.models.Snapshot) -> archivebox.crawls.models.Crawl | None
:canonical: archivebox.cli.archivebox_update._get_snapshot_crawl

```{autodoc2-docstring} archivebox.cli.archivebox_update._get_snapshot_crawl
```
````

````{py:function} _build_filtered_snapshots_queryset(**kwargs)
:canonical: archivebox.cli.archivebox_update._build_filtered_snapshots_queryset

```{autodoc2-docstring} archivebox.cli.archivebox_update._build_filtered_snapshots_queryset
```
````

````{py:function} run_scheduled_maintenance(*, batch_size: int = 500)
:canonical: archivebox.cli.archivebox_update.run_scheduled_maintenance

```{autodoc2-docstring} archivebox.cli.archivebox_update.run_scheduled_maintenance
```
````

````{py:function} update(filter_patterns: collections.abc.Iterable[str] = (), filter_type: str = 'query', status: str | None = None, url__icontains: str | None = None, url__istartswith: str | None = None, tag: str | None = None, crawl_id: str | None = None, folder_id: str | uuid.UUID | None = None, limit: int | None = None, sort: str | None = None, search: str | None = None, before: float | None = None, after: float | None = None, resume: str | None = None, batch_size: int = 500, continuous: bool = False, migrate_only: bool = False, rescan: bool = False, storage: str | None = None, reverse: bool = False, stop_daemon_stack: bool = True, user=None, **options) -> None
:canonical: archivebox.cli.archivebox_update.update

```{autodoc2-docstring} archivebox.cli.archivebox_update.update
```
````

````{py:function} drain_old_archive_dirs(resume_from: str | None = None, batch_size: int = 500, reverse: bool = False, *, directories: list[pathlib.Path] | None = None) -> dict[str, int]
:canonical: archivebox.cli.archivebox_update.drain_old_archive_dirs

```{autodoc2-docstring} archivebox.cli.archivebox_update.drain_old_archive_dirs
```
````

````{py:function} process_all_db_snapshots(batch_size: int = 500, resume: str | None = None, wait_for_turn=None, reverse: bool = False, migrate: bool = False) -> dict[str, int]
:canonical: archivebox.cli.archivebox_update.process_all_db_snapshots

```{autodoc2-docstring} archivebox.cli.archivebox_update.process_all_db_snapshots
```
````

````{py:function} process_filtered_snapshots(filter_patterns: collections.abc.Iterable[str], filter_type: str, status: str | None, url__icontains: str | None, url__istartswith: str | None, tag: str | None, crawl_id: str | None, limit: int | None, sort: str | None, search: str | None, before: float | None, after: float | None, resume: str | None, batch_size: int, folder_id: str | uuid.UUID | None = None, queue_for_archiving: bool = True, reverse: bool = False, wait_for_turn=None, user=None) -> dict[str, typing.Any]
:canonical: archivebox.cli.archivebox_update.process_filtered_snapshots

```{autodoc2-docstring} archivebox.cli.archivebox_update.process_filtered_snapshots
```
````

````{py:function} print_stats(stats: dict)
:canonical: archivebox.cli.archivebox_update.print_stats

```{autodoc2-docstring} archivebox.cli.archivebox_update.print_stats
```
````

````{py:function} main(**kwargs)
:canonical: archivebox.cli.archivebox_update.main

```{autodoc2-docstring} archivebox.cli.archivebox_update.main
```
````

````{py:function} register_update_jobs()
:canonical: archivebox.cli.archivebox_update.register_update_jobs

```{autodoc2-docstring} archivebox.cli.archivebox_update.register_update_jobs
```
````

````{py:data} job_flags
:canonical: archivebox.cli.archivebox_update.job_flags
:value: >
   'register_update_jobs(...)'

```{autodoc2-docstring} archivebox.cli.archivebox_update.job_flags
```

````
