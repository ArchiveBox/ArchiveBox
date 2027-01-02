import json
import signal
from pathlib import Path
from typing import cast

from archivebox.config import CONSTANTS
from archivebox.exports.export_formats import ARCHIVE_FORMATS
from archivebox.exports.export_service import export_lock, launch_next_export
from archivebox.exports.queryset import export_queryset, get_export_queryset, normalize_export_query
from archivebox.machine.models import Process
from django.contrib.auth import get_user_model
from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from django.utils.dateparse import parse_datetime


class Command(BaseCommand):
    help = "Export the selected snapshots to a server directory."

    def add_arguments(self, parser):
        parser.add_argument("--query", required=True)
        parser.add_argument("--user", default="")
        parser.add_argument("--public-only", action="store_true")
        parser.add_argument("--before", default="")
        parser.add_argument("--format", choices=ARCHIVE_FORMATS, required=True)
        parser.add_argument("--destination", required=True)
        parser.add_argument("--process-id", default="")
        parser.add_argument("--max-bytes", type=int, default=0)
        parser.add_argument("--parts", action="store_true")
        parser.add_argument("--previous", default="")

    def handle(self, *args, **options):
        if not options["process_id"]:
            return self.export(None, options)

        # The launcher already recorded this PID and start time. A supplied
        # job ID alone must never let another command finish a queued export.
        process = Process.current()
        if process.worker_type != "site-export" or str(process.pk) != options["process_id"] or options["destination"] not in process.cmd:
            raise CommandError("Process does not belong to this export.")

        # Selection and permission checks can fail before the writer starts.
        # Advance the queue even when nobody is polling this child's status.
        from archivebox.services.process_service import ProcessService

        try:
            ProcessService.run(process, lambda: self.export(process, options))
        finally:
            launch_next_export()

    def export(self, process, options):
        from archivebox.config.common import normalize_runtime_config
        from archivebox.plugins.discovery import plugin_operation
        from django.conf import settings

        query = normalize_export_query(options["query"])
        user = None
        if options["user"]:
            user = get_user_model().objects.filter(pk=options["user"], is_active=True).first()
            if user is None or (
                not options["public_only"] and (not cast(User, user).is_staff or not cast(User, user).has_perm("core.view_snapshot"))
            ):
                raise CommandError("The export user no longer has permission to view these snapshots.")
        title = query.get("domain") or "Snapshots"
        destination = Path(options["destination"])
        if not destination.is_absolute():
            raise CommandError("Export destination must be an absolute path.")
        before = parse_datetime(options["before"]) if options["before"] else timezone.now()
        if before is None:
            raise CommandError("Invalid selection cutoff.")

        def progress(state):
            self.stdout.write(json.dumps(state))
            self.stdout.flush()

        def stop_export(signum, frame):
            # Let the writer remove only this unfinished part before releasing
            # the kernel lock and advancing the server queue.
            raise CommandError("Export stopped")

        def timeout_export(signum, frame):
            raise CommandError("Export timed out")

        old_handler = signal.signal(signal.SIGTERM, stop_export)
        old_alarm_handler = signal.signal(signal.SIGALRM, timeout_export)
        try:
            identity = process or Process.current()
            attributes = {
                "process.id": str(identity.pk),
                "process.parent_id": str(identity.parent_id or ""),
                "process.type": identity.process_type,
                "worker.type": identity.worker_type,
            }
            if user is not None:
                attributes.update({"user.id": str(user.pk), "user.name": user.get_username()})
                if getattr(user, "email", None):
                    attributes["user.email"] = cast(User, user).email

            with export_lock(), plugin_operation("site_export", normalize_runtime_config(settings.CONFIG), attributes=attributes):
                # Bound the background worker itself, including blocked file I/O.
                # Start after queue admission so waiting does not spend its budget.
                signal.alarm((process.timeout if process else 0) or CONSTANTS.MAX_HOOK_RUNTIME_SECONDS)
                queryset = get_export_queryset(query, user=user, public_only=options["public_only"], selection_before=before)
                if process:
                    from archivebox.core.share_review import approved_captures
                    from archivebox.exports.export_service import export_approval

                    # Reapply consent to the writer's actual SQL, including
                    # continuations. A new login can appear while queued.
                    _, scope = export_approval(process)
                    approved = approved_captures(queryset, scope)
                    if queryset.exclude(pk__in=approved.values("pk")).exists():
                        raise CommandError("The selection changed. Review these captures again.")
                    queryset = approved
                elif getattr(self, "_called_from_command_line", False):
                    # Only the CLI has a terminal. Internal Python callers pass
                    # an already authorized selection to the writer.
                    from archivebox.exports.export_service import review_cli_export

                    queryset = review_cli_export(queryset, options["format"], user)
                previous = None
                if options["previous"]:
                    prior = Process.objects.get(
                        pk=options["previous"],
                        worker_type="site-export",
                        status=Process.StatusChoices.EXITED,
                        exit_code=0,
                    )
                    if not process or process.parent_id != prior.pk:
                        raise ValueError("Process does not belong to this export.")
                    previous = Path(prior.cmd[prior.cmd.index("--destination") + 1])
                # A queued job may have waited hours. Reject any replacement of
                # the resolved parent before the writer exclusively creates the
                # job directory. Direct CLI exports choose their own destination.
                if process and (
                    destination.parent.resolve() != destination.parent
                    or not destination.is_relative_to((CONSTANTS.DATA_DIR / "exports").resolve())
                ):
                    raise CommandError("Export directory changed while queued.")
                export_queryset(
                    queryset,
                    options["format"],
                    output=destination,
                    parts=options["parts"],
                    previous=previous,
                    max_bytes=options["max_bytes"],
                    public_only=options["public_only"],
                    title=title,
                    progress=progress,
                )

        except Exception as error:
            raise CommandError(str(error)) from error
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, old_alarm_handler)
            signal.signal(signal.SIGTERM, old_handler)
