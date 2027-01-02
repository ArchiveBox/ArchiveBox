"""Reconcile a queued batch of portable snapshots."""

import sys
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError

from archivebox.machine.models import Process
from archivebox.workers.filesystem_background_jobs import RESCAN_COMMAND, filesystem_background_jobs, rescan_command, job_queue


class Command(BaseCommand):
    help = __doc__ or ""

    def add_arguments(self, parser):
        parser.add_argument("paths", nargs="+")
        parser.add_argument("--storage")
        parser.add_argument("--process-id", type=UUID, required=True)

    def handle(self, *args, **options):
        process = Process.objects.filesystem_background_jobs(job_queue.worker_types(scanned=True)).get(pk=options["process_id"])
        prefix: list[str] = list(RESCAN_COMMAND)
        if options["storage"]:
            prefix.append(f"--storage={options['storage']}")
        expected = [*prefix, *options["paths"]]
        if process.cmd != [sys.executable, "-m", "archivebox", *expected, "--process-id", str(process.pk)]:
            raise CommandError("The Process does not belong to this rescan.")
        code = 1
        try:
            if prefix != rescan_command():
                raise ValueError("Storage destination changed.")
            job = filesystem_background_jobs()[process.worker_type]
            job["run"](job["parse"](options["paths"]), process.pk)
            code = 0
        except (OSError, ValueError) as error:
            Process.objects.filter(pk=process.pk).update(stderr=str(error))
            raise CommandError(str(error)) from error
        finally:
            # The bar describes outstanding ingestion only. Clear it on
            # success and failure, leaving the outcome on the Process.
            job_queue.clear(process.pk)
            process.refresh_from_db()
            process.mark_exited(exit_code=code)
