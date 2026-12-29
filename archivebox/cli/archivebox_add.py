#!/usr/bin/env python3
from __future__ import annotations

from uuid import UUID

__package__ = "archivebox.cli"
__command__ = "archivebox add"

import sys
import os
import signal
from pathlib import Path

from typing import Any, TYPE_CHECKING

import rich_click as click

from archivebox.cli import cli_queryset, get_cli_user_pk
from archivebox.config import CONSTANTS
from archivebox.misc.util import enforce_types, docstring
from archivebox.misc.util import parse_filesize_to_bytes


if TYPE_CHECKING:
    from django.db.models import QuerySet
    from archivebox.crawls.models import Crawl
    from archivebox.core.models import Snapshot


def _collect_input_urls(args: tuple[str, ...], *, parser: str = "auto") -> list[str]:
    from archivebox.misc.jsonl import read_args_or_stdin
    from archivebox.misc.util import validate_url

    urls: list[str] = []
    for record in read_args_or_stdin(args):
        url = record.get("url")
        if isinstance(url, str) and url:
            try:
                urls.append(validate_url(url))
            except ValueError as err:
                raise click.BadParameter(str(err), param_hint="URL") from err

        urls_field = record.get("urls")
        if isinstance(urls_field, str):
            for line in urls_field.splitlines():
                line = line.strip()
                if line and not line.startswith("#"):
                    try:
                        urls.append(validate_url(line))
                    except ValueError as err:
                        raise click.BadParameter(str(err), param_hint="URL") from err

    return urls


def http_add_label(origin: str, source: str) -> str:
    # Both extension submission paths share endpoints with other clients.
    # Origin is a display hint only. Never store arbitrary header values.
    if origin.startswith(("chrome-extension://", "moz-extension://", "safari-web-extension://")):
        source = "Browser Extension"
    return f"archivebox add (from {source})"


@enforce_types
def add(
    urls: str | list[str],
    snapshot_ids: list[str] | None = None,
    depth: int | str = 0,
    max_urls: int | None = None,
    crawl_max_size: int | str | None = None,
    crawl_timeout: int | None = None,
    snapshot_max_size: int | str | None = None,
    crawl_max_concurrent_snapshots: int | None = None,
    tag: str = "",
    url_allowlist: str = "",
    url_denylist: str = "",
    parser: str = "auto",
    plugins: str = "",
    persona: str = "Default",
    index_only: bool = False,
    bg: bool = False,
    created_by_id: int | None = None,
    config: dict[str, Any] | None = None,
    folder_id: UUID | None = None,
    label: str = "",
) -> tuple[Crawl, QuerySet[Snapshot]]:
    """Add a URL list or imported URL document to a new Crawl."""

    from rich import print

    supplied_limits = {
        "CRAWL_MAX_URLS": max_urls,
        "CRAWL_MAX_SIZE": crawl_max_size,
        "CRAWL_TIMEOUT": crawl_timeout,
        "SNAPSHOT_MAX_SIZE": snapshot_max_size,
    }
    depth = int(depth)
    max_urls = int(max_urls or 0)
    crawl_max_size = parse_filesize_to_bytes(crawl_max_size)
    crawl_timeout = int(crawl_timeout or 0)
    snapshot_max_size = parse_filesize_to_bytes(snapshot_max_size)
    from archivebox.config.permissions import USER, HOSTNAME
    from archivebox.config.common import _environment_config, get_config
    from archivebox.core.permissions import PERMISSIONS_PRIVATE, normalize_permissions, permits_snapshot_link

    config_overrides = dict(config or {})
    runtime_config = get_config()
    crawl_max_concurrent_snapshots_override = crawl_max_concurrent_snapshots is not None
    if crawl_max_concurrent_snapshots is None:
        crawl_max_concurrent_snapshots = runtime_config.CRAWL_MAX_CONCURRENT_SNAPSHOTS
    crawl_max_concurrent_snapshots = int(crawl_max_concurrent_snapshots or 0)

    if depth not in (0, 1, 2, 3, 4):
        raise ValueError("Depth must be 0-4")
    if max_urls < 0:
        raise ValueError("max_urls must be >= 0")
    if crawl_max_size < 0:
        raise ValueError("crawl_max_size must be >= 0")
    if crawl_timeout < 0:
        raise ValueError("crawl_timeout must be >= 0")
    if snapshot_max_size < 0:
        raise ValueError("snapshot_max_size must be >= 0")
    if crawl_max_concurrent_snapshots < 0:
        raise ValueError("crawl_max_concurrent_snapshots must be >= 0")

    # import models once django is set up
    from archivebox.crawls.models import Crawl
    from archivebox.personas.models import Persona
    from archivebox.misc.logging_util import printable_filesize
    from archivebox.misc.system import get_dir_size
    from archivebox.core.shutdown_util import foreground_parent_watchdog, foreground_shutdown_signals
    from django.utils import timezone

    from archivebox.core.models import Folder, Snapshot

    if folder_id is not None and not cli_queryset(Folder, "change").filter(pk=folder_id).exists():
        raise ValueError("Folder does not exist")
    created_by_id = created_by_id or get_cli_user_pk()
    started_at = timezone.now()

    if isinstance(urls, str):
        source_text = urls
    else:
        from archivebox.misc.util import validate_url

        source_text = "\n".join(validate_url(str(url)) for url in urls)

    persona_name = (persona or "Default").strip() or "Default"
    persona_obj = Persona.get_or_create_named(persona_name)
    effective_persona_config = get_config(persona=persona_obj)

    # 2. Create a new Crawl with inline URLs
    # Foreground add must claim runner ownership before publishing runnable
    # work. Otherwise an existing server runner can lease the new Crawl in the
    # gap between Crawl.objects.create() and current_command(), then be killed
    # by the newer add process halfway through its first Snapshot hook.
    command = None
    if not bg and not index_only:
        from archivebox.machine.models import Process
        from archivebox.core.takeover_util import current_command
        from archivebox.crawls.affinity import matches_current_machine

        # This foreground reservation is itself a claim. Leave it to a peer
        # if we cannot run the crawl, or the local supervisor will loop forever.
        if matches_current_machine(config_overrides.get("CRAWL_AFFINITY", effective_persona_config.CRAWL_AFFINITY)):
            command = current_command(Process.TypeChoices.ADD, data_dir=CONSTANTS.DATA_DIR)
        else:
            bg = True

    cli_args = [*sys.argv]
    if cli_args[0].lower().endswith("archivebox"):
        cli_args[0] = "archivebox"
    cmd_str = " ".join(cli_args)

    timestamp = timezone.now().strftime("%Y-%m-%d__%H-%M-%S")

    plugins = plugins or ""
    # A saved public persona can predate a stricter Compose default. Freeze
    # the narrower audience on new adds without exposing a private persona
    # when the submitting node has a more permissive default.
    permissions = str(effective_persona_config.PERMISSIONS)
    if default := _environment_config().get("PERMISSIONS"):
        visibility = normalize_permissions(default)
        if not permits_snapshot_link(permissions, visibility):
            permissions = visibility

    crawl_config = {
        # Both visibility and expiration are assigned when add creates the
        # crawl, before a worker (possibly on another machine) can claim it.
        "PERMISSIONS": permissions,
        "DELETE_AFTER": effective_persona_config.DELETE_AFTER,
        **({"INDEX_ONLY": True} if index_only else {}),
        **({"PLUGINS": plugins} if plugins else {}),
        # An explicit value can match this node and differ on the owner.
        **({"CRAWL_MAX_CONCURRENT_SNAPSHOTS": crawl_max_concurrent_snapshots} if crawl_max_concurrent_snapshots_override else {}),
        **({"CRAWL_MAX_URLS": max_urls} if supplied_limits["CRAWL_MAX_URLS"] is not None else {}),
        **({"CRAWL_MAX_SIZE": crawl_max_size} if supplied_limits["CRAWL_MAX_SIZE"] is not None else {}),
        **({"CRAWL_TIMEOUT": crawl_timeout} if supplied_limits["CRAWL_TIMEOUT"] is not None else {}),
        **({"SNAPSHOT_MAX_SIZE": snapshot_max_size} if supplied_limits["SNAPSHOT_MAX_SIZE"] is not None else {}),
        **({"PARSER": parser} if parser != "auto" else {}),
        # Discovery can run on a different node. Freeze the submitting
        # environment's URL boundaries before any links are queued.
        "URL_ALLOWLIST": url_allowlist or effective_persona_config.URL_ALLOWLIST,
        "URL_DENYLIST": url_denylist or effective_persona_config.URL_DENYLIST,
    }
    # Caller-supplied overrides (e.g. {"ONLY_NEW": False}) are the highest
    # priority for crawl-frozen keys. Runtime-derived execution keys are
    # stripped by Crawl.save() and rederived when hooks run.
    crawl_config.update(config_overrides)

    # A single URL is also the crawl's public-facing source. Resolve it before
    # taking the queue lock. Mixed imports are classified per Snapshot below.
    from archivebox.misc.util import is_public_target

    if crawl_config["PERMISSIONS"] != PERMISSIONS_PRIVATE and source_text.startswith(("https://", "http://")) and "\n" not in source_text:
        if not is_public_target(source_text):
            crawl_config["PERMISSIONS"] = PERMISSIONS_PRIVATE

    # Crawl.urls is the user's submitted source, not a derived work queue for
    # this add path. Keeping it byte-for-byte readable is what lets API/UI/CLI
    # callers audit or resume imports without losing RSS/Netscape/JSON metadata
    # that is not representable as one plain URL per line.
    try:
        crawl = Crawl(
            urls=source_text,
            max_depth=depth,
            tags_str=tag,
            folder_id=folder_id,
            persona_id=persona_obj.id,
            label=label or f"{USER}@{HOSTNAME} $ {cmd_str} [{timestamp}]"[:64],
            created_by_id=created_by_id,
            status=Crawl.StatusChoices.QUEUED,
            retry_at=None if index_only else timezone.now(),
            config=crawl_config,
        )
        from archivebox.misc.db import sqlite_immediate_transaction_mode, uses_crawl_claims

        if command is not None and uses_crawl_claims():
            from django.db import transaction
            from archivebox.crawls.locks import queue_crawl_on_machine

            # The local takeover gate cannot stop a peer picking up a new
            # foreground add while its supervised runner is starting.
            with sqlite_immediate_transaction_mode("default"), transaction.atomic():
                crawl.save(force_insert=True)
                queue_crawl_on_machine(crawl.pk.hex, command.machine_id)
        else:
            crawl.save(force_insert=True)
        first_url = crawl.get_urls_list()[0] if crawl.get_urls_list() else ""
    except BaseException:
        if command is not None:
            command.mark_exited(exit_code=1)
        raise
    if command is not None:
        command.url = first_url
        command.save(update_fields=["url", "modified_at"])

    print(f"[green]\\[+] Created Crawl {crawl.id} with max_depth={depth}[/green]")
    print(f"    [dim]First URL: {first_url}[/dim]")

    # The runner parses Crawl.urls after claiming the Crawl, then persists the
    # resulting depth-0 Snapshot facts. Recursive discoveries start at depth 1.

    if index_only:
        print("[yellow]\\[*] Index-only mode - URLs queued, runner not started[/yellow]")
        return crawl, crawl.snapshot_set.none()

    # 5. Start the crawl runner to process the queue
    #    The runner will:
    #    - Process Crawl -> create Snapshots from all URLs
    #    - Process Snapshots -> run extractors
    #    - Parser extractors discover new URLs -> create child Snapshots
    #    - Repeat until max_depth reached

    if bg:
        # Background mode: just queue work and return (background runner via server will pick it up).
        print(
            "[yellow]\\[*] URLs queued. The background runner will process them (run `archivebox server` or `archivebox run --daemon` if not already running).[/yellow]",
        )
    else:
        # Foreground mode: run full crawl runner until all work is done
        print("[green]\\[*] Starting crawl runner to process crawl...[/green]")
        from django.db import DatabaseError

        from archivebox.core.takeover_util import (
            command_owns_foreground_runner,
            foreground_runner_owner,
            standby_until_foreground_runner_needed,
        )
        from archivebox.workers.models import RETRY_AT_MAX
        from archivebox.workers.supervisord_util import get_existing_supervisord_process, run_runner_worker, stop_own_supervisord_process

        assert command is not None
        exit_code = 0
        interactive_interrupts = sys.stdin.isatty() and (sys.stdout.isatty() or sys.stderr.isatty())

        def interrupt_hook() -> None:
            raise KeyboardInterrupt

        def crawl_is_complete() -> bool:
            # A queued crawl with only paused snapshots cannot run until a user resumes one.
            crawl.refresh_from_db(fields=["status", "retry_at"])
            return crawl.status not in crawl.RUNNABLE_STATES or crawl.retry_at == RETRY_AT_MAX

        def takeover_in_progress() -> bool:
            try:
                owner = foreground_runner_owner(data_dir=CONSTANTS.DATA_DIR)
            except DatabaseError:
                # Keep the original disconnect traceback unless the new owner is known.
                return False
            return owner is not None and owner.id != command.id

        try:
            try:
                with (
                    foreground_shutdown_signals(
                        first_signal_message=None,
                        interrupt_handlers={signal.SIGINT: interrupt_hook},
                    ),
                    foreground_parent_watchdog(),
                ):
                    while True:
                        standby = standby_until_foreground_runner_needed(
                            command,
                            data_dir=CONSTANTS.DATA_DIR,
                            work_is_complete=crawl_is_complete,
                        )
                        if standby["work_completed"]:
                            break
                        exit_code = run_runner_worker(
                            ["--crawl-id", str(crawl.id)],
                            name=f"worker_runner_add_{os.getpid()}",
                            interactive_interrupts=interactive_interrupts,
                            config=get_config(crawl=crawl),
                            takeover_in_progress=takeover_in_progress,
                        )
                        crawl.refresh_from_db(fields=["status", "retry_at"])
                        if exit_code == 0 and crawl.status == crawl.StatusChoices.SEALED:
                            break
                        # A shared supervisord can be stopped by another
                        # foreground owner (for example `archivebox server`
                        # shutting down) and stop the one-shot add runner while
                        # this add's crawl is still runnable. Keep the add
                        # process alive so it can re-enter the normal
                        # foreground-runner ownership loop and finish its crawl.
                        supervisor_gone = exit_code == 1 and get_existing_supervisord_process(quiet=True) is None
                        if crawl.status in crawl.RUNNABLE_STATES and (exit_code in (0, 130, 143) or supervisor_gone):
                            continue
                        if exit_code == 0:
                            break
                        if not command_owns_foreground_runner(command, data_dir=CONSTANTS.DATA_DIR):
                            continue
                        raise SystemExit(exit_code)
            except KeyboardInterrupt:
                exit_code = 130
                print("\n[red][X] archivebox add interrupted.[/red]")
                print("[yellow]Hint: resume this crawl with:[/yellow]")
                print(f"    [green]archivebox run --crawl-id={crawl.id}[/green]")
                raise SystemExit(exit_code)
        finally:
            command.mark_exited(exit_code=exit_code)
            stop_own_supervisord_process()

        # Print summary for foreground runs
        try:
            crawl.refresh_from_db()
            # Limit-paused URLs have no output directory yet.
            captured = Snapshot.objects.filter(crawl_id=crawl.pk, downloaded_at__isnull=False)
            try:
                from django.db.models import Count, Sum

                totals = captured.aggregate(snapshot_count=Count("id"), total_bytes=Sum("output_size"))
                snapshots_count = int(totals["snapshot_count"] or 0)
                total_bytes = int(totals["total_bytes"] or 0)
            except Exception:
                snapshots_count = captured.count()
                total_bytes, _, _ = get_dir_size(crawl.output_dir)
            total_size = printable_filesize(total_bytes)
            total_time = timezone.now() - started_at
            total_seconds = int(total_time.total_seconds())
            mins, secs = divmod(total_seconds, 60)
            hours, mins = divmod(mins, 60)
            if hours:
                duration_str = f"{hours}h {mins}m {secs}s"
            elif mins:
                duration_str = f"{mins}m {secs}s"
            else:
                duration_str = f"{secs}s"

            # Output dir relative to DATA_DIR
            try:
                rel_output = Path(crawl.output_dir).relative_to(CONSTANTS.DATA_DIR)
                rel_output_str = f"./{rel_output}"
            except Exception:
                rel_output_str = str(crawl.output_dir)

            from archivebox.core.routes_util import build_admin_url

            admin_url = build_admin_url(f"/admin/crawls/crawl/{crawl.id}/change/", config=runtime_config)

            if snapshots_count:
                print("\n[bold]snapshot output saved to:[/bold]")
                for snapshot in captured.order_by("created_at").iterator():
                    click.echo(f"  {snapshot.output_dir}")
            print("\n[bold]crawl logs and setup:[/bold]")
            click.echo(f"  {rel_output_str}")
            click.echo(f"  {admin_url}")
            print(f"\n[bold]total urls snapshotted:[/bold] {snapshots_count}")
            print(f"[bold]total size:[/bold] {total_size}")
            print(f"[bold]total time:[/bold] {duration_str}")
        except Exception:
            # Summary is best-effort; avoid failing the command if something goes wrong
            pass

    # 6. Return the list of Snapshots in this crawl
    snapshots = crawl.snapshot_set.all()
    return crawl, snapshots


@click.command()
@click.option(
    "--depth",
    "-d",
    type=click.Choice([str(i) for i in range(5)]),
    default="0",
    help="Recursively archive linked pages up to N hops away",
)
@click.option(
    "--crawl-algorithm",
    type=click.Choice(["auto", "urls-one-by-one", "urls-all-at-once"]),
    help="Override CRAWL_ALGORITHM for this crawl. Auto uses urls-all-at-once.",
)
@click.option("--max-urls", type=int, default=None, help="Maximum URLs for this crawl; omitted uses configured defaults (0 = unlimited)")
@click.option(
    "--crawl-max-size",
    default=None,
    help="Maximum total crawl size in bytes or units like 45mb / 1gb; omitted uses configured defaults (0 = unlimited)",
)
@click.option(
    "--crawl-timeout",
    type=int,
    default=None,
    help="Maximum crawl runtime in seconds; omitted uses configured defaults (0 = unlimited)",
)
@click.option(
    "--snapshot-max-size",
    default=None,
    help="Maximum snapshot size in bytes or units like 45mb / 1gb; omitted uses configured defaults (0 = unlimited)",
)
@click.option("--crawl-max-concurrent-snapshots", type=int, default=None, help="Maximum snapshots to archive concurrently within one crawl")
@click.option("--folder-id", type=click.UUID, default=None, help="Folder for newly created snapshots")
@click.option("--tag", "-t", default="", help="Comma-separated list of tags to add to each snapshot e.g. tag1,tag2,tag3")
@click.option("--url-allowlist", "--domain-allowlist", default="", help="Comma-separated URL/domain allowlist for this crawl")
@click.option("--url-denylist", "--domain-denylist", default="", help="Comma-separated URL/domain denylist for this crawl")
@click.option("--parser", default="auto", help="Parser for reading input URLs (auto, txt, html, rss, json, jsonl, netscape, ...)")
@click.option(
    "--plugins",
    "-p",
    default="",
    help="Comma-separated capture plugins (e.g. title,screenshot). An empty selection uses configured defaults.",
)
@click.option("--extract", default="", help="Comma-separated plugins or output types to extract e.g. title,pdf,text/html,image,...")
@click.option("--persona", default="Default", help="Authentication profile to use when archiving")
@click.option(
    "--only-new/--no-only-new",
    "only_new",
    default=None,
    help="Skip URLs that already have a snapshot (default: inherit from ONLY_NEW config). "
    "Pass --no-only-new to force re-archive of URLs that already exist.",
)
@click.option("--index-only", is_flag=True, help="Just add the URLs to the index without archiving them now")
@click.option("--overwrite", is_flag=True, help="Re-archive URLs even if they already exist (alias for --no-only-new)")
@click.option("--update", is_flag=True, help="Re-archive URLs even if they already exist (alias for --no-only-new)")
@click.option("--bg", is_flag=True, help="Run archiving in background (queue work and return immediately)")
@click.argument("urls", nargs=-1, type=click.Path())
@docstring(add.__doc__)
def main(**kwargs):
    """Add a new URL or list of URLs to your archive"""

    from archivebox.core.shutdown_util import foreground_parent_watchdog, foreground_shutdown_signals

    with foreground_shutdown_signals(), foreground_parent_watchdog():
        raw_urls = kwargs.pop("urls")
        if raw_urls:
            urls = _collect_input_urls(raw_urls, parser=kwargs.get("parser", "auto"))
        elif not sys.stdin.isatty():
            urls = sys.stdin.read()
        else:
            urls = []
        if not urls:
            raise click.UsageError("No URLs provided. Pass URLs as arguments or via stdin.")
        if int(kwargs.get("max_urls") or 0) < 0:
            raise click.BadParameter("max_urls must be 0 or a positive integer.", param_hint="--max-urls")
        if int(kwargs.get("crawl_timeout") or 0) < 0:
            raise click.BadParameter("crawl_timeout must be 0 or a positive integer.", param_hint="--crawl-timeout")
        try:
            if kwargs.get("crawl_max_size") is not None:
                kwargs["crawl_max_size"] = parse_filesize_to_bytes(kwargs["crawl_max_size"])
        except ValueError as err:
            raise click.BadParameter(str(err), param_hint="--crawl-max-size") from err
        try:
            if kwargs.get("snapshot_max_size") is not None:
                kwargs["snapshot_max_size"] = parse_filesize_to_bytes(kwargs["snapshot_max_size"])
        except ValueError as err:
            raise click.BadParameter(str(err), param_hint="--snapshot-max-size") from err
        if kwargs.get("crawl_max_concurrent_snapshots") is not None and int(kwargs["crawl_max_concurrent_snapshots"]) < 0:
            raise click.BadParameter("crawl_max_concurrent_snapshots must be at least 0.", param_hint="--crawl-max-concurrent-snapshots")

        # Translate --only-new/--no-only-new into a crawl config override.
        # add() takes config overrides as a dict; no per-flag kwargs.
        overwrite = kwargs.pop("overwrite", False)
        update = kwargs.pop("update", False)
        only_new = kwargs.pop("only_new", None)
        extract = kwargs.pop("extract", "")
        if overwrite or update:
            only_new = False
        if only_new is not None:
            kwargs["config"] = {"ONLY_NEW": bool(only_new)}
        if algorithm := kwargs.pop("crawl_algorithm", None):
            kwargs.setdefault("config", {})["CRAWL_ALGORITHM"] = algorithm
        if extract:
            from archivebox.plugins.discovery import get_plugin_catalog

            catalog = get_plugin_catalog()
            tokens = [token.strip() for token in extract.split(",") if token.strip()]
            plugin_names = {name.lower(): name for name in catalog}
            selected = [plugin_names[token.lower()] for token in tokens if token.lower() in plugin_names]
            selected += catalog.matching_output(tokens)
            if not selected:
                raise click.UsageError(f"No plugins found matching extract types: {extract}")
            existing = [token.strip() for token in (kwargs.get("plugins") or "").split(",") if token.strip()]
            kwargs["plugins"] = ",".join(dict.fromkeys([*existing, *selected]))

        from archivebox.machine.models import Process

        # CLI commands own their process record and logs. Queue model saves
        # must not register a process implicitly: HTTP add() shares that path.
        process = Process.current()
        exit_code = 0
        # Let the foreground runner use this command's explicit selection
        # for service startup and capture. A separate worker claiming queued
        # work still applies its own environment.
        inherited = None
        if kwargs.get("plugins") and not (kwargs.get("bg") or kwargs.get("index_only")):
            inherited = os.environ.pop("PLUGINS", None)
        try:
            add(urls=urls, **kwargs)
        except BaseException:
            exit_code = 1
            raise
        finally:
            if inherited is not None:
                os.environ["PLUGINS"] = inherited
            # --bg/--index-only return without the foreground runner's cleanup.
            # Leaving them RUNNING makes the active-process index accumulate
            # historical CLI commands forever, defeating bounded recovery.
            if process.status == Process.StatusChoices.RUNNING:
                process.mark_exited(exit_code=exit_code)


if __name__ == "__main__":
    main()
