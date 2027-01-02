__package__ = "archivebox.cli"
__command__ = "archivebox"
from click.exceptions import Exit
import os
import sys
from contextlib import redirect_stdout
from importlib import import_module

import rich_click as click
from rich.console import Console

from archivebox.config.version import VERSION

STDERR = Console(stderr=True)


if "--debug" in sys.argv:
    os.environ["DEBUG"] = "True"
    sys.argv.remove("--debug")

# Universal `--init` flag: when passed to ANY subcommand (e.g. `archivebox server --init`,
# `archivebox add --init`, `archivebox shell --init`), run a `quick` archivebox init before
# the subcommand executes. `--quick-init` is the old server spelling. Strip either from
# argv here so each subcommand's own click parser never sees it. Ignored for `help` and
# `init` themselves.
if "--init" in sys.argv or "--quick-init" in sys.argv:
    sys.argv = [arg for arg in sys.argv if arg not in ("--init", "--quick-init")]
    os.environ["ARCHIVEBOX_WANTS_INIT"] = "1"


def get_cli_user():
    """Keep authenticated callers bound to their identity even when invoking nested commands."""
    from django.contrib.auth.models import User

    context = click.get_current_context(silent=True)
    if context is None:
        return None
    principal = context.find_object(User)
    username = context.meta.get("archivebox.username")
    if principal is not None:
        if username is not None and username != principal.username:
            raise click.UsageError("--user cannot override an authenticated user.")
        return principal
    if username is None or username == "system":
        return None
    if "archivebox.user" not in context.meta:
        try:
            context.meta["archivebox.user"] = User.objects.get(username=username, is_active=True)
        except User.DoesNotExist as error:
            raise click.BadParameter("Unknown or inactive user.", param_hint="--user") from error
    return context.meta["archivebox.user"]


def cli_user_is_restricted():
    user = get_cli_user()
    return user is not None and not (user.is_active and user.is_superuser)


def require_cli_superuser():
    if cli_user_is_restricted():
        raise click.ClickException("This collection-wide operation requires a superuser.")


def require_cli_add(model):
    user = get_cli_user()
    if user is None or (user.is_active and user.is_superuser):
        return
    if not (user.is_active and user.is_staff and user.has_perm(f"{model._meta.app_label}.add_{model._meta.model_name}")):
        raise click.ClickException(f"Permission denied to create {model._meta.verbose_name}.")


def _select_cli_user(ctx, param, value):
    from click.core import ParameterSource

    # Click shares meta across groups and ctx.invoke (including list --reindex).
    # A nested default must never reset the user's explicit selection.
    if ctx.get_parameter_source(param.name) != ParameterSource.DEFAULT:
        if not value.strip() or ctx.meta.get("archivebox.username", value) != value:
            raise click.BadParameter("Specify a single nonempty username.")
        ctx.meta["archivebox.username"] = value
    if isinstance(ctx.command, click.Group):
        return
    # update must check migrations before its first ORM lookup.
    command = ctx.find_root().invoked_subcommand
    if command == "update":
        return
    if (
        command in {"config", "server", "plugin"}
        or (command == "importer" and ctx.info_name == "create")
        or ctx.info_name == "transfer-owner"
    ):
        require_cli_superuser()
    else:
        get_cli_user()


def _add_user_option(command):
    # Search and list share a command object, which Click also caches between invocations.
    if any(param.name == "user" for param in command.params):
        return
    command.params.append(
        click.Option(
            ["--user"],
            default="system",
            show_default=True,
            expose_value=False,
            callback=_select_cli_user,
            help="Apply this user's permissions and ownership.",
        ),
    )
    if isinstance(command, click.Group):
        for child in command.commands.values():
            _add_user_option(child)


def get_cli_user_pk():
    from archivebox.base_models.models import get_or_create_system_user_pk

    user = get_cli_user()
    return user.pk if user else get_or_create_system_user_pk()


def cli_queryset(model, action="view", *, user=None):
    """Apply model permissions and the same row scope as admin before filtering or paging."""
    from archivebox.core.permissions import scoped_records

    user = user if user is not None else get_cli_user()
    rows = model.objects.all()
    if user is None or (user.is_active and user.is_superuser):
        return rows
    ctx = click.get_current_context(silent=True)
    # Only explicit local --user selections include direct link visibility.
    # An authenticated MCP/API principal retains its existing admin scope.
    direct = action == "view" and ctx is not None and ctx.meta.get("archivebox.user") is user
    if not (direct and model._meta.model_name in {"snapshot", "crawl"}) and not user.has_perm(
        f"{model._meta.app_label}.{action}_{model._meta.model_name}",
    ):
        return rows.none()
    return scoped_records(user, rows, action, direct=direct)


def _report_skipped(count):
    ctx = click.get_current_context(silent=True)
    if not count or ctx is None:
        return
    if "archivebox.skipped" not in ctx.meta:
        ctx.meta["archivebox.skipped"] = 0

        # Nested commands and JSONL pipelines must leave stdout machine-readable.
        @ctx.find_root().call_on_close
        def report_skipped():
            total = ctx.meta["archivebox.skipped"]
            click.echo(f"Warning: skipped {total} row{'s' if total != 1 else ''} due to inadequate permissions.", err=True)

    ctx.meta["archivebox.skipped"] += count


def cli_action_queryset(rows, action="change", *, user=None):
    """Intersect a visible selection with the write scope only after sorting and limiting."""
    user = user if user is not None else get_cli_user()
    if user is None or (user.is_active and user.is_superuser):
        return rows
    allowed = cli_queryset(rows.model, action, user=user).values("pk")
    if rows.query.is_sliced:
        # Preserve the limited set even when ordering uses a search annotation
        # that exists only on the inner query.
        rows = rows.model.objects.filter(pk__in=rows.values("pk"))
    # Count in SQL so a large collection doesn't need a Python set of every
    # read-only ID. Hidden records were already excluded from the input.
    if click.get_current_context(silent=True):
        _report_skipped(rows.exclude(pk__in=allowed).order_by().values("pk").distinct().count())
    return rows.filter(pk__in=allowed)


def cli_action_record(model, action="change", **lookup):
    """Missing rows still raise DoesNotExist. Read-only rows are skipped."""
    from django.db.models import Exists, OuterRef

    rows = cli_queryset(model)
    if not cli_user_is_restricted():
        return rows.get(**lookup)
    allowed = cli_queryset(model, action).filter(pk=OuterRef("pk"))
    record = rows.annotate(_cli_allowed=Exists(allowed)).get(**lookup)
    if record._cli_allowed:
        return record
    _report_skipped(1)
    return None


def cli_can_create_record(model, record):
    """Check JSONL references before from_json can follow an unscoped FK or upsert."""
    if not cli_user_is_restricted():
        return True
    from archivebox.core.models import Folder, Snapshot
    from archivebox.crawls.models import Crawl
    from archivebox.personas.models import Persona
    from archivebox.misc.util import equivalent_urls

    require_cli_add(model)
    for field, related, action in (("folder_id", Folder, "change"), ("persona_id", Persona, "view"), ("crawl_id", Crawl, "change")):
        if not record.get(field):
            continue
        related_rows = cli_queryset(related).filter(pk=record[field])
        if action == "change":
            related_rows = cli_action_queryset(related_rows)
        if not related_rows.exists():
            return False
    if model is Snapshot and record.get("crawl_id") and record.get("url"):
        existing = Snapshot.objects.filter(crawl_id=record["crawl_id"], url__in=equivalent_urls(record["url"]))
        if existing.exists():
            return cli_action_queryset(cli_queryset(Snapshot).filter(pk__in=existing.values("pk"))).exists()
    return True


class ArchiveBoxGroup(click.Group):
    """lazy loading click group for archivebox commands"""

    meta_commands = {
        "help": "archivebox.cli.archivebox_help.main",
        "version": "archivebox.cli.archivebox_version.main",
        "mcp": "archivebox.cli.archivebox_mcp.main",
        "oneshot": "archivebox.cli.archivebox_oneshot.main",
    }
    setup_commands = {
        "init": "archivebox.cli.archivebox_init.main",
        "install": "archivebox.cli.archivebox_install.main",
    }
    # Model commands (CRUD operations via subcommands)
    model_commands = {
        "folder": "archivebox.cli.archivebox_folder.main",
        "importer": "archivebox.cli.archivebox_importer.main",
        "crawl": "archivebox.cli.archivebox_crawl.main",
        "snapshot": "archivebox.cli.archivebox_snapshot.main",
        "archiveresult": "archivebox.cli.archivebox_archiveresult.main",
        "tag": "archivebox.cli.archivebox_tag.main",
        "binary": "archivebox.cli.archivebox_binary.main",
        "process": "archivebox.cli.archivebox_process.main",
        "machine": "archivebox.cli.archivebox_machine.main",
        "persona": "archivebox.cli.archivebox_persona.main",
    }
    archive_commands = {
        # High-level commands
        "add": "archivebox.cli.archivebox_add.main",
        "extract": "archivebox.cli.archivebox_extract.main",
        "list": "archivebox.cli.archivebox_list.main",
        "remove": "archivebox.cli.archivebox_remove.main",
        "run": "archivebox.cli.archivebox_run.main",
        "update": "archivebox.cli.archivebox_update.main",
        "status": "archivebox.cli.archivebox_status.main",
        "search": "archivebox.cli.archivebox_search.main",
        "config": "archivebox.cli.archivebox_config.main",
        "schedule": "archivebox.cli.archivebox_schedule.main",
        "server": "archivebox.cli.archivebox_server.main",
        "shell": "archivebox.cli.archivebox_shell.main",
        "manage": "archivebox.cli.archivebox_manage.main",
        # Introspection commands
        "pluginmap": "archivebox.cli.archivebox_pluginmap.main",
        "plugin": "archivebox.cli.archivebox_plugin.main",
    }
    all_subcommands = {
        **meta_commands,
        **setup_commands,
        **model_commands,
        **archive_commands,
    }
    renamed_commands = {
        "setup": "install",
        "import": "add",
        "archive": "add",
    }

    @classmethod
    def get_canonical_name(cls, cmd_name):
        return cls.renamed_commands.get(cmd_name, cmd_name)

    @classmethod
    def _needs_django_for_lazy_import(cls, cmd_name: str) -> bool:
        wants_help = any(arg in ("-h", "--help", "--version") for arg in sys.argv[1:])
        return not wants_help and (cmd_name in cls.archive_commands or cmd_name in cls.model_commands)

    @classmethod
    def _setup_django_for_lazy_import(cls, cmd_name: str) -> None:
        if not cls._needs_django_for_lazy_import(cmd_name):
            return

        from django.apps import apps

        if apps.ready:
            return

        from archivebox.config.django import setup_django

        setup_django()

    def get_command(self, ctx, cmd_name):
        # handle renamed commands
        if cmd_name in self.renamed_commands:
            new_name = self.renamed_commands[cmd_name]
            STDERR.print(
                f" [violet]Hint:[/violet] `archivebox {cmd_name}` has been renamed to `archivebox {new_name}`",
            )
            cmd_name = new_name
            ctx.invoked_subcommand = cmd_name

        # handle lazy loading of commands
        if cmd_name in self.all_subcommands:
            self._setup_django_for_lazy_import(cmd_name)
            command = self._lazy_load(cmd_name)
            if cmd_name in self.model_commands or cmd_name in self.archive_commands and cmd_name not in {"manage", "shell", "pluginmap"}:
                _add_user_option(command)
            return command

        # fall-back to using click's default command lookup
        return super().get_command(ctx, cmd_name)

    @classmethod
    def _lazy_load(cls, cmd_name_or_path):
        import_path = cls.all_subcommands.get(cmd_name_or_path)
        if import_path is None:
            import_path = cmd_name_or_path
        modname, funcname = import_path.rsplit(".", 1)

        mod = import_module(modname)
        func = vars(mod)[funcname]

        if func.__doc__ is None:
            raise ValueError(f"lazy loading of {import_path} failed - no docstring found on method")

        return func


@click.group(cls=ArchiveBoxGroup, invoke_without_command=True)
@click.option("--help", "-h", is_flag=True, help="Show help")
@click.version_option(VERSION, "-v", "--version", package_name="archivebox", message="%(version)s")
@click.pass_context
def cli(ctx, help=False):
    """ArchiveBox: The self-hosted internet archive"""

    subcommand = ArchiveBoxGroup.get_canonical_name(ctx.invoked_subcommand)

    # if --help is passed or no subcommand is given, show custom help message
    if help or ctx.invoked_subcommand is None:
        ctx.invoke(ctx.command.get_command(ctx, "help"))

    # if the subcommand is in archive_commands or model_commands,
    # then we need to set up the django environment and check that we're in a valid data folder
    wants_help = any(arg in ("-h", "--help", "--version") for arg in sys.argv[1:])
    if not wants_help and (subcommand in ArchiveBoxGroup.archive_commands or subcommand in ArchiveBoxGroup.model_commands):
        try:
            # RUNSERVER_WORKER sets the web-worker markers on its own child.
            # Setting them on the server parent leaks them through supervisord
            # into runners waiting for takeover, which then register themselves
            # as web workers and trigger spurious runner_watch reloads.
            from archivebox.config.django import setup_django
            from archivebox.misc.checks import check_data_folder, check_migrations

            setup_django()
            persistent = subcommand in {"server", "run"} or (
                subcommand == "manage"
                and any(name in sys.argv[1:] for name in ("runserver", "supervisord", "supervisord_watchdog", "runner_watch"))
            )
            if not persistent:
                from django.conf import settings
                from archivebox.config.common import normalize_runtime_config
                from archivebox.plugins.discovery import current_process_attributes, plugin_operation

                # Click closes this resource after the actual finite command,
                # including its preflight work. Persistent workers instead end
                # their own operation contexts after each active iteration.
                ctx.with_resource(
                    plugin_operation(
                        f"archivebox {subcommand}",
                        normalize_runtime_config(settings.CONFIG),
                        attributes=current_process_attributes(),
                    ),
                )
            if os.environ.get("ARCHIVEBOX_WANTS_INIT") == "1" and subcommand not in ("init", "help"):
                # Universal `--init` was passed: build/upgrade the data folder before
                # the regular preflight runs, so it succeeds on a fresh dir and an
                # out-of-date schema both. Drop the env var afterwards so spawned
                # subprocesses (supervisord workers, daphne, runner, etc.) inherit
                # a clean env and don't re-trigger init in every child.
                from archivebox.cli.archivebox_init import init as archivebox_init

                archivebox_init(quick=True)
                os.environ.pop("ARCHIVEBOX_WANTS_INIT", None)
            check_data_folder()
            if subcommand != "update" and not check_migrations(auto_apply=True, persistent=persistent):
                from archivebox.machine.models import Machine

                # Host registration and config reconciliation belong to CLI
                # startup; get_config() is also used by read-only HTTP views.
                Machine.current()
        except Exception as e:
            STDERR.print(f"[red][X] Error setting up Django or checking data folder: {e}[/red]")
            if subcommand not in ("manage", "shell"):  # not all management commands need django to be setup beforehand
                raise


def main(args=None, prog_name=None):
    # A foreground runner can borrow another command's Supervisor. Consume its
    # private settings before loading collection constants or starting Django.
    if sys.argv[1:3] == ["run", "--no-stdin"] and os.environ.get("SUPERVISOR_PROCESS_NAME"):
        if path := os.environ.pop("ARCHIVEBOX_RUNNER_ENV", None):
            import json

            with open(path) as stream:
                info = os.fstat(stream.fileno())
                if not os.path.basename(path).startswith("archivebox-runner-") or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                    raise ValueError("Expected a private foreground runner environment")
                changes = json.load(stream)
                os.unlink(path)
            for key, value in changes.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    from archivebox.config.constants import CONSTANTS

    os.environ.setdefault("ABX_PLUGINS_DIR", str(CONSTANTS.USER_PLUGINS_DIR))

    # show `docker run archivebox xyz` in help messages if running in docker
    IN_DOCKER = os.environ.get("IN_DOCKER", False) in ("1", "true", "True", "TRUE", "yes")
    IS_TTY = sys.stdin.isatty()
    prog_name = prog_name or (f"docker compose run{'' if IS_TTY else ' -T'} archivebox" if IN_DOCKER else "archivebox")

    previous_unraisablehook = sys.unraisablehook

    def ignore_shutdown_unraisable(unraisable):
        if isinstance(unraisable.exc_value, (KeyboardInterrupt, SystemExit)):
            return
        previous_unraisablehook(unraisable)

    sys.unraisablehook = ignore_shutdown_unraisable
    try:
        cli(args=args, prog_name=prog_name, standalone_mode=False)
    except click.Abort:
        STDERR.print("\n[red][X] Got CTRL+C. Exiting...[/red]")
        raise SystemExit(130) from None
    except click.ClickException as err:
        err.show()
        raise SystemExit(err.exit_code) from None
    except Exit as err:
        raise SystemExit(err.exit_code) from None
    except KeyboardInterrupt:
        STDERR.print("\n[red][X] Got CTRL+C. Exiting...[/red]")
        raise SystemExit(130) from None
    finally:
        sys.unraisablehook = previous_unraisablehook
        supervisor_util = sys.modules.get("archivebox.workers.supervisord_util")
        if supervisor_util is not None:
            # Short commands can start a foreground-owned search daemon too.
            # Finish its cleanup before another CLI can borrow a dying stack.
            with redirect_stdout(sys.stderr):
                for manager in supervisor_util.managers.values():
                    manager.stop_own_supervisord_process()


if __name__ == "__main__":
    main()
