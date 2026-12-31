from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Stop a foreground-owned supervisord if its exact ArchiveBox owner Process exits."

    def add_arguments(self, parser):
        parser.add_argument("--supervisord-process-id", required=True)
        parser.add_argument("--interval", type=float, default=1.0)

    def handle(self, *args, **kwargs):
        from archivebox.workers.supervisord_util import supervisord

        supervisord().watch_owner(kwargs["supervisord_process_id"], interval=float(kwargs["interval"]))
