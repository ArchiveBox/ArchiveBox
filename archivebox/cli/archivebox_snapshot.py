#!/usr/bin/env python3

"""
archivebox snapshot <action> [args...] [--filters]

Manage Snapshot records.

Actions:
    create  - Create Snapshots from URLs or Crawl JSONL
    list    - List Snapshots as JSONL (with optional filters)
    update  - Update Snapshots from stdin JSONL
    delete  - Delete Snapshots from stdin JSONL

Examples:
    # Create
    archivebox snapshot create https://example.com --tag=news
    archivebox crawl create https://example.com | archivebox snapshot create

    # List with filters
    archivebox snapshot list --status=queued
    archivebox snapshot list --url__icontains=example.com

    # Update
    archivebox snapshot list --tag=old | archivebox snapshot update --tag=new

    # Delete
    archivebox snapshot list --url__icontains=spam.com | archivebox snapshot delete --yes
"""

__package__ = "archivebox.cli"
__command__ = "archivebox snapshot"

from typing import cast
import sys
import json
from pathlib import Path
from collections.abc import Iterable, Iterator
from itertools import islice

import rich_click as click

from archivebox.cli import (
    cli_action_queryset,
    cli_action_record,
    cli_can_create_record,
    cli_queryset,
    cli_user_is_restricted,
    get_cli_user,
    get_cli_user_pk,
    require_cli_add,
)
from rich import print as rprint
from django.db.models import QuerySet

SNAPSHOT_FILTER_TYPE_CHOICES = ("exact", "substring", "regex", "domain", "tag", "timestamp", "query")
SNAPSHOT_LIST_CHUNK_SIZE = 5000


def iter_snapshot_json(queryset: QuerySet, *, include_private_fields=True, visible_folders=None) -> Iterator[dict[str, object]]:
    from archivebox.core.models import Snapshot, SnapshotTag

    fields = tuple(dict.fromkeys(Snapshot.SERIALIZED_FIELDS.values()))
    if include_private_fields:
        fields += ("config", "notes")
    rows = queryset.values(*fields).iterator(chunk_size=SNAPSHOT_LIST_CHUNK_SIZE)
    while batch := list(islice(rows, SNAPSHOT_LIST_CHUNK_SIZE)):
        tags_by_snapshot = {row["id"]: [] for row in batch}
        tag_rows = (
            SnapshotTag.objects.filter(snapshot_id__in=tags_by_snapshot).order_by("tag__name").values_list("snapshot_id", "tag__name")
        )
        for snapshot_id, tag_name in tag_rows:
            tags_by_snapshot[snapshot_id].append(tag_name)

        for row in batch:
            if row["folder_id"] and visible_folders is not None and row["folder_id"] not in visible_folders:
                row["folder_id"] = row["folder__name"] = None
            yield Snapshot.serialize_record(row, tags_by_snapshot[row["id"]], jsonl=True, include_private_fields=include_private_fields)


# =============================================================================
# CREATE
# =============================================================================


def create_snapshots(
    urls: Iterable[str],
    tag: str = "",
    status: str = "queued",
    depth: int = 0,
    created_by_id: int | None = None,
    folder_id=None,
) -> int:
    """
    Create Snapshots from URLs or stdin JSONL (Crawl or Snapshot records).
    Pass-through: Records that are not Crawl/Snapshot/URL are output unchanged.

    Exit codes:
        0: Success
        1: Failure
    """
    from archivebox.misc.jsonl import (
        read_args_or_stdin,
        write_record,
        TYPE_SNAPSHOT,
        TYPE_CRAWL,
    )
    from archivebox.misc.util import validate_url
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl

    if status not in Snapshot.StatusChoices.values:
        raise click.BadParameter(f"Invalid snapshot status: {status}", param_hint="--status")
    require_cli_add(Snapshot)
    created_by_id = created_by_id or get_cli_user_pk()
    is_tty = sys.stdout.isatty()

    # Collect all input records
    records = list(read_args_or_stdin(urls))

    if not records:
        rprint("[yellow]No URLs or Crawls provided. Pass URLs as arguments or via stdin.[/yellow]", file=sys.stderr)
        return 1

    # Process each record - handle Crawls and plain URLs/Snapshots
    created_snapshots = []
    pass_through_count = 0

    for record in records:
        if folder_id is not None:
            record["folder_id"] = str(folder_id)
        record_type = record.get("type", "")

        try:
            if record_type == TYPE_CRAWL:
                # Pass through the Crawl record itself first
                if not is_tty:
                    write_record(record)

                # Input is a Crawl - get or create it, then create Snapshots for its URLs
                crawl = None
                crawl_id = record.get("id")
                if crawl_id:
                    try:
                        crawl = cli_action_record(Crawl, id=crawl_id)
                    except Crawl.DoesNotExist:
                        if cli_user_is_restricted():
                            continue
                        crawl = Crawl.from_json(record, overrides={"created_by_id": created_by_id})
                elif cli_can_create_record(Crawl, record):
                    crawl = Crawl.from_json(record, overrides={"created_by_id": created_by_id})

                if not crawl:
                    continue

                # Create snapshots for each URL in the crawl
                for url in crawl.get_urls_list():
                    try:
                        validate_url(url)
                    except ValueError as err:
                        rprint(f"[red]Error creating snapshot: {err}[/red]", file=sys.stderr)
                        continue
                    merged_tags = crawl.tags_str
                    if tag:
                        merged_tags = f"{merged_tags},{tag}" if merged_tags else tag
                    snapshot_record = {
                        "url": url,
                        "tags": merged_tags,
                        "crawl_id": str(crawl.id),
                        "folder_id": str(folder_id) if folder_id else record.get("folder_id"),
                        "depth": depth,
                        "status": status,
                    }
                    if not cli_can_create_record(Snapshot, snapshot_record):
                        continue
                    snapshot = Snapshot.from_json(
                        snapshot_record,
                        overrides={"created_by_id": created_by_id, "crawl": crawl},
                        queue_for_extraction=False,
                    )
                    if snapshot:
                        created_snapshots.append(snapshot)
                        if not is_tty:
                            write_record(snapshot.to_json())

            elif record_type == TYPE_SNAPSHOT or record.get("url"):
                # Input is a Snapshot or plain URL
                if record.get("url"):
                    validate_url(str(record["url"]))
                if tag and not record.get("tags"):
                    record["tags"] = tag
                if status:
                    record["status"] = status
                record["depth"] = record.get("depth", depth)

                if record.get("id") and cli_user_is_restricted():
                    # The generic importer patches arbitrary model attributes.
                    # Never let a JSONL patch reassign ownership or parent IDs.
                    if cli_action_record(Snapshot, pk=record["id"]) is None:
                        continue
                    record = {key: record[key] for key in ("id", "title", "status", "bookmarked_at") if key in record}
                elif not cli_can_create_record(Snapshot, record):
                    continue
                snapshot = Snapshot.from_json(record, overrides={"created_by_id": created_by_id}, queue_for_extraction=False)
                if snapshot:
                    created_snapshots.append(snapshot)
                    if not is_tty:
                        write_record(snapshot.to_json())

            else:
                # Pass-through: output records we don't handle
                if not is_tty:
                    write_record(record)
                pass_through_count += 1

        except Exception as e:
            rprint(f"[red]Error creating snapshot: {e}[/red]", file=sys.stderr)
            continue

    if not created_snapshots:
        ctx = click.get_current_context(silent=True)
        if ctx and ctx.meta.get("archivebox.skipped"):
            return 0
        if pass_through_count > 0:
            rprint(f"[dim]Passed through {pass_through_count} records, no new snapshots[/dim]", file=sys.stderr)
            return 0
        rprint("[red]No snapshots created[/red]", file=sys.stderr)
        return 1

    rprint(f"[green]Created {len(created_snapshots)} snapshots[/green]", file=sys.stderr)

    if is_tty:
        for snapshot in created_snapshots:
            rprint(f"  [dim]{snapshot.id}[/dim] {snapshot.url[:60]}", file=sys.stderr)

    return 0


# =============================================================================
# LIST
# =============================================================================


def snapshot_filter_options(*, default_filter_type: str):
    def validate_patterns(ctx, param, patterns):
        from click.core import ParameterSource

        # An explicit query that expands to an empty shell variable must never
        # become an unfiltered update or removal. Bare list still lists all.
        explicit = ctx.get_parameter_source("filter_type") == ParameterSource.COMMANDLINE
        if ctx.params.get("search") == "query" or (ctx.params.get("filter_type") == "query" and (explicit or patterns)):
            if not " ".join(patterns).strip():
                raise click.UsageError("Provide a nonempty query.")
        return patterns

    def decorate(func):
        for decorator in reversed(
            (
                click.option("--status", "-s", help="Filter by status (queued, started, sealed)"),
                click.option("--url__icontains", help="Filter by URL contains"),
                click.option("--url__istartswith", help="Filter by URL starts with"),
                click.option("--tag", "-t", help="Filter by tag name"),
                click.option("--crawl-id", help="Filter by crawl ID"),
                click.option("--folder-id", type=click.UUID, help="Select a folder or smart folder"),
                click.option("--limit", "-n", type=int, help="Limit number of results"),
                click.option("--sort", "-o", type=str, help="Field to sort by, e.g. url, created_at, bookmarked_at, downloaded_at"),
                click.option("--search", help="Search mode to use for positional query"),
                click.option("--before", type=float, help="Only snapshots bookmarked before timestamp"),
                click.option("--after", type=float, help="Only snapshots bookmarked after timestamp"),
                click.option(
                    "--filter-type",
                    "-f",
                    type=click.Choice(SNAPSHOT_FILTER_TYPE_CHOICES),
                    show_default=True,
                    default=default_filter_type,
                    help="Use -f query for UI searches, e.g. 'tag:docs AND (site:python.org OR ~url:csv)'.",
                ),
                click.argument("filter_patterns", nargs=-1, callback=validate_patterns),
            ),
        ):
            func = decorator(func)
        return func

    return decorate


def snapshot_output_options(func):
    for decorator in reversed(
        (
            click.option(
                "--format",
                "export_format",
                type=click.Choice(["rss", "csv", "jsonl", "html_zip", "wacz"]),
                help="Export the selected snapshots.",
            ),
            click.option("--output", type=click.Path(path_type=Path), help="Metadata file or absolute archive destination directory."),
            click.option("--export-query", help="Snapshot view filters as a URL query string, e.g. folder=ID&q=research."),
            click.option("--csv", "-C", type=str, help="Print output as CSV with the provided fields, e.g.: timestamp,url,title"),
            click.option("--json", "as_json", is_flag=True, help="Print output as a JSON array"),
            click.option("--html", "as_html", is_flag=True, help="Print output as HTML"),
            click.option("--with-headers", is_flag=True, help="Include column headers in structured output"),
        ),
    ):
        func = decorator(func)
    return func


def build_snapshot_queryset(
    *,
    user=None,
    **kwargs,
) -> QuerySet:
    from archivebox.core.models import Snapshot

    return cli_queryset(Snapshot, user=user).search(**kwargs)


def list_snapshots(
    csv: str | None = None,
    as_json: bool = False,
    as_html: bool = False,
    with_headers: bool = False,
    export_format: str | None = None,
    output: Path | None = None,
    export_query: str | None = None,
    reindex: bool = False,
    **kwargs,
) -> int:
    """
    List Snapshots as JSONL with optional filters.

    Exit codes:
        0: Success (even if no results)
    """
    from archivebox.misc.jsonl import write_records
    from django.contrib.admin.options import IncorrectLookupParameters
    from django.core.exceptions import SuspiciousOperation, ValidationError

    output_formats = sum(bool(output_format) for output_format in (csv, as_json, as_html, export_format))
    if reindex:
        from archivebox.cli.archivebox_update import main as update

        if output_formats or with_headers or output is not None or export_query is not None:
            raise click.UsageError("Choose either --reindex or list output options.")
        # Only snapshot filters remain in kwargs. Invoke the same command so
        # runner ownership, interruption and partial failures behave identically.
        ctx = click.get_current_context()
        assert ctx is not None
        ctx.invoke(update, index_only=True, **kwargs)
        return 0

    if output_formats > 1:
        rprint("[red]Choose only one output format: --format, --csv, --json, or --html[/red]", file=sys.stderr)
        return 2
    if with_headers and not output_formats:
        rprint("[red]--with-headers requires --csv, --json, or --html[/red]", file=sys.stderr)
        return 2

    if output is not None and not export_format:
        rprint("[red]--output requires --format[/red]", file=sys.stderr)
        return 2
    is_tty = sys.stdout.isatty() and not output_formats

    try:
        if export_query is not None or export_format:
            from archivebox.core.exports import get_export_queryset

            from archivebox.core.models import Snapshot

            queryset = get_export_queryset(export_query or "", user=get_cli_user(), public_only=False, queryset=cli_queryset(Snapshot))
            queryset = queryset.search(**kwargs)
        else:
            queryset = build_snapshot_queryset(**kwargs)
    except (ValueError, IncorrectLookupParameters, SuspiciousOperation, ValidationError) as err:
        rprint(f"[red]{err}[/red]", file=sys.stderr)
        return 2

    if getattr(queryset, "search_partial", False):
        rprint("Showing confirmed matches. Search limits or unavailable content left some snapshots unchecked.", file=sys.stderr)

    metadata_options = {}
    if cli_user_is_restricted():
        from archivebox.core.models import Folder
        from django.utils.functional import SimpleLazyObject

        metadata_options = {
            "include_private_fields": False,
            "visible_folders": SimpleLazyObject(lambda: set(cli_queryset(Folder).values_list("pk", flat=True))),
        }

    if export_format:
        from archivebox.core.exports import ARCHIVE_FORMATS, write_snapshot_metadata

        try:
            if export_format in ARCHIVE_FORMATS:
                if output is None or not output.is_absolute():
                    raise ValueError("Archive exports require --output with an absolute destination directory.")
                from django.apps import apps

                if not apps.is_installed("archivebox.domains"):
                    raise ValueError("Archive exports require the domains app.")
                from archivebox.domains.exports import export_snapshots_to_directory

                result = export_snapshots_to_directory(queryset, destination=output, format=export_format)
                sys.stdout.write(json.dumps(result, default=str) + "\n")
            elif output is not None:
                with output.open("x", encoding="utf-8", newline="") as destination:
                    write_snapshot_metadata(queryset, export_format, destination, **metadata_options)
            else:
                write_snapshot_metadata(queryset, export_format, sys.stdout, **metadata_options)
        except (ValueError, OSError) as error:
            rprint(f"[red]{error}[/red]", file=sys.stderr)
            return 2
        return 0

    count = 0
    if as_json or as_html:
        from archivebox.core.models import SnapshotQuerySet

        rows = cast(SnapshotQuerySet, queryset.select_related("folder", "crawl__created_by", "crawl__persona").prefetch_related("tags"))
        rendered = rows.to_json(with_headers=with_headers) if as_json else rows.to_html(with_headers=with_headers)
        sys.stdout.write(rendered)
        if rendered and not rendered.endswith("\n"):
            sys.stdout.write("\n")
        rprint(f"[dim]Listed {rows.count()} snapshots[/dim]", file=sys.stderr)
        return 0

    if csv:
        cols = [col.strip() for col in csv.split(",") if col.strip()]
        if not cols:
            rprint("[red]No CSV columns provided[/red]", file=sys.stderr)
            return 2
        if with_headers:
            sys.stdout.write(",".join(cols))
            sys.stdout.write("\n")
        for snapshot in (
            queryset.select_related("folder", "crawl__created_by", "crawl__persona")
            .prefetch_related("tags")
            .iterator(chunk_size=SNAPSHOT_LIST_CHUNK_SIZE)
        ):
            sys.stdout.write(snapshot.to_csv(cols=cols, separator=","))
            sys.stdout.write("\n")
            count += 1
        rprint(f"[dim]Listed {count} snapshots[/dim]", file=sys.stderr)
        return 0

    if not is_tty:
        count = write_records(iter_snapshot_json(queryset, **metadata_options))
        rprint(f"[dim]Listed {count} snapshots[/dim]", file=sys.stderr)
        return 0

    for snapshot in queryset.iterator(chunk_size=SNAPSHOT_LIST_CHUNK_SIZE):
        status_color = {
            "queued": "yellow",
            "started": "blue",
            "sealed": "green",
        }.get(snapshot.status, "dim")
        rprint(f"[{status_color}]{snapshot.status:8}[/{status_color}] [dim]{snapshot.id}[/dim] {snapshot.url[:60]}")
        count += 1

    rprint(f"[dim]Listed {count} snapshots[/dim]", file=sys.stderr)
    return 0


# =============================================================================
# UPDATE
# =============================================================================


def update_snapshots(
    status: str | None = None,
    tag: str | None = None,
    folder_id=None,
    unfile: bool = False,
) -> int:
    """
    Update Snapshots from stdin JSONL.

    Reads Snapshot records from stdin and applies updates.
    Uses PATCH semantics - only specified fields are updated.

    Exit codes:
        0: Success
        1: No input or error
    """
    from django.utils import timezone

    from archivebox.misc.jsonl import read_stdin, write_record
    from archivebox.core.models import Snapshot, apply_explicit_status

    is_tty = sys.stdout.isatty()

    from archivebox.core.models import Folder

    if folder_id is not None and not cli_queryset(Folder, "change").filter(pk=folder_id).exists():
        raise click.ClickException("Folder not found.")
    if folder_id is not None and unfile:
        raise click.UsageError("Choose --folder-id or --unfile.")
    records = list(read_stdin())
    if not records:
        rprint("[yellow]No records provided via stdin[/yellow]", file=sys.stderr)
        return 1

    updated_count = 0
    for record in records:
        snapshot_id = record.get("id")
        if not snapshot_id:
            continue

        try:
            snapshot = cli_action_record(Snapshot, id=snapshot_id)
            if snapshot is None:
                continue

            if status:
                if status not in Snapshot.StatusChoices.values:
                    rprint(f"[red]Invalid snapshot status: {status}[/red]", file=sys.stderr)
                    continue
                apply_explicit_status(snapshot, status)
            if tag:
                from archivebox.core.models import Tag

                tag_obj, _ = Tag.get_or_create_by_name(tag, defaults={"created_by_id": get_cli_user_pk()})
                snapshot.tags.add(tag_obj)
                snapshot.safe_update({"modified_at": timezone.now()}, refresh=False)

            if folder_id is not None or unfile:
                Folder.move_snapshots(cli_queryset(Snapshot, "change").filter(pk=snapshot.pk), None if unfile else folder_id)
            if not status and not tag and folder_id is None and not unfile:
                snapshot.safe_update({"modified_at": timezone.now()}, refresh=False)
            updated_count += 1

            if not is_tty:
                snapshot.refresh_from_db()
                write_record(snapshot.to_json())

        except Snapshot.DoesNotExist:
            rprint(f"[yellow]Snapshot not found: {snapshot_id}[/yellow]", file=sys.stderr)
            continue

    rprint(f"[green]Updated {updated_count} snapshots[/green]", file=sys.stderr)
    return 0


# =============================================================================
# DELETE
# =============================================================================


def delete_snapshots(yes: bool = False, dry_run: bool = False) -> int:
    """
    Delete Snapshots from stdin JSONL.

    Requires --yes flag to confirm deletion.

    Exit codes:
        0: Success
        1: No input or missing --yes flag
    """
    from archivebox.misc.jsonl import read_stdin
    from archivebox.core.models import Snapshot

    records = list(read_stdin())
    if not records:
        rprint("[yellow]No records provided via stdin[/yellow]", file=sys.stderr)
        return 1

    snapshot_ids = [r.get("id") for r in records if r.get("id")]

    if not snapshot_ids:
        rprint("[yellow]No valid snapshot IDs in input[/yellow]", file=sys.stderr)
        return 1

    snapshots = cli_action_queryset(cli_queryset(Snapshot).filter(id__in=snapshot_ids), "delete")
    count = snapshots.count()

    if count == 0:
        rprint("[yellow]No matching snapshots found[/yellow]", file=sys.stderr)
        return 0

    if dry_run:
        rprint(f"[yellow]Would delete {count} snapshots (dry run)[/yellow]", file=sys.stderr)
        for snapshot in snapshots:
            rprint(f"  [dim]{snapshot.id}[/dim] {snapshot.url[:60]}", file=sys.stderr)
        return 0

    if not yes:
        rprint("[red]Use --yes to confirm deletion[/red]", file=sys.stderr)
        return 1

    # Django's total includes cascaded rows such as files and results.
    _, deleted = snapshots.delete()
    deleted_count = deleted.get(Snapshot._meta.label, 0)
    rprint(f"[green]Deleted {deleted_count} snapshots[/green]", file=sys.stderr)
    return 0


# =============================================================================
# CLI Commands
# =============================================================================


@click.group()
def main():
    """Manage Snapshot records."""
    pass


@main.command("create")
@click.argument("urls", nargs=-1)
@click.option("--tag", "-t", default="", help="Comma-separated tags to add")
@click.option("--status", "-s", default="queued", help="Initial status (default: queued)")
@click.option("--depth", "-d", type=int, default=0, help="Crawl depth (default: 0)")
@click.option("--folder-id", type=click.UUID)
def create_cmd(urls: tuple, tag: str, status: str, depth: int, folder_id):
    """Create Snapshots from URLs or stdin JSONL."""
    sys.exit(create_snapshots(urls, tag=tag, status=status, depth=depth, folder_id=folder_id))


@main.command("list")
@snapshot_output_options
@snapshot_filter_options(default_filter_type="substring")
def list_cmd(**kwargs):
    """List Snapshots as JSONL."""
    sys.exit(list_snapshots(**kwargs))


@main.command("update")
@click.option("--status", "-s", help="Set status")
@click.option("--tag", "-t", help="Add tag")
@click.option("--folder-id", type=click.UUID)
@click.option("--unfile", is_flag=True, help="Remove the folder assignment.")
def update_cmd(status: str | None, tag: str | None, folder_id, unfile):
    """Update Snapshots from stdin JSONL."""
    sys.exit(update_snapshots(status=status, tag=tag, folder_id=folder_id, unfile=unfile))


@main.command("delete")
@click.option("--yes", "-y", is_flag=True, help="Confirm deletion")
@click.option("--dry-run", is_flag=True, help="Show what would be deleted")
def delete_cmd(yes: bool, dry_run: bool):
    """Delete Snapshots from stdin JSONL."""
    sys.exit(delete_snapshots(yes=yes, dry_run=dry_run))


if __name__ == "__main__":
    main()
