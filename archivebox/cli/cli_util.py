"""
Shared CLI utilities for ArchiveBox commands.

This module contains common utilities used across multiple CLI commands,
extracted to avoid code duplication.
"""

__package__ = "archivebox.cli"

import sys
from collections.abc import Callable

from django.db.models import Model, QuerySet
from rich import print as rprint


def apply_filters(queryset, filter_kwargs: dict, limit: int | None = None):
    """
    Apply Django-style filters from CLI kwargs to a QuerySet.

    Supports: --status=queued, --url__icontains=example, --id__in=uuid1,uuid2

    Args:
        queryset: Django QuerySet to filter
        filter_kwargs: Dict of filter key-value pairs from CLI
        limit: Optional limit on results

    Returns:
        Filtered QuerySet

    Example:
        queryset = Snapshot.objects.all()
        filter_kwargs = {'status': 'queued', 'url__icontains': 'example.com'}
        filtered = apply_filters(queryset, filter_kwargs, limit=10)
    """
    filters = {}
    for key, value in filter_kwargs.items():
        if value is None or key in ("limit", "offset"):
            continue
        # Handle CSV lists for __in filters
        if key.endswith("__in") and isinstance(value, str):
            value = [v.strip() for v in value.split(",")]
        filters[key] = value

    if filters:
        queryset = queryset.filter(**filters)
    if limit:
        queryset = queryset[:limit]

    return queryset


def delete_records[T: Model](
    model: type[T],
    *,
    yes: bool,
    dry_run: bool,
    preview: Callable[[T], str],
    delete: Callable[[QuerySet[T]], tuple[int, dict[str, int]]] | None = None,
) -> int:
    """Delete the selected crawl or snapshot rows after CLI confirmation."""
    from archivebox.cli import cli_action_queryset, cli_queryset
    from archivebox.misc.jsonl import read_stdin

    name = model._meta.model_name
    ids = []
    has_records = False
    for record in read_stdin():
        has_records = True
        if pk := record.get("id"):
            ids.append(pk)

    if not has_records:
        rprint("[yellow]No records provided via stdin[/yellow]", file=sys.stderr)
        return 1
    if not ids:
        rprint(f"[yellow]No valid {name} IDs in input[/yellow]", file=sys.stderr)
        return 1

    # Preview and deletion must honor the same per-user permissions.
    rows = cli_action_queryset(cli_queryset(model).filter(pk__in=ids), "delete")
    count = rows.count()
    if not count:
        rprint(f"[yellow]No matching {name}s found[/yellow]", file=sys.stderr)
        return 0
    if dry_run:
        rprint(f"[yellow]Would delete {count} {name}s (dry run)[/yellow]", file=sys.stderr)
        for row in rows:
            rprint(f"  [dim]{row.pk}[/dim] {preview(row)}", file=sys.stderr)
        return 0
    if not yes:
        rprint("[red]Use --yes to confirm deletion[/red]", file=sys.stderr)
        return 1

    # Django's total also includes cascaded files and results.
    _, deleted = delete(rows) if delete else rows.delete()
    rprint(f"[green]Deleted {deleted.get(model._meta.label, 0)} {name}s[/green]", file=sys.stderr)
    return 0
