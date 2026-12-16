import os
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, connection


class Command(BaseCommand):
    help = "Compact the SQLite database after stopping ArchiveBox and backing up the collection."

    def add_arguments(self, parser):
        parser.add_argument("--into", type=Path, metavar="FILE", help="Write a compact copy to a new file and keep the original.")

    def handle(self, *args, **options):
        if connection.vendor != "sqlite":
            raise CommandError("This command requires a SQLite collection.")
        destination = options["into"]
        if destination is not None:
            destination = destination.expanduser().absolute()
            if os.path.lexists(destination):
                raise CommandError(f"{destination} already exists. Choose a new file.")

        # SQLite rebuilds generated columns during VACUUM. The collection's
        # Django connection registers their functions, including archivebox_reversed_domain.
        self.stdout.write(f"Compacting {connection.settings_dict['NAME']}...")
        try:
            with connection.cursor() as cursor:
                if destination is None:
                    cursor.execute("VACUUM")
                else:
                    cursor.execute("VACUUM INTO %s", [str(destination)])
        except DatabaseError as error:
            raise CommandError(str(error)) from error
        self.stdout.write(f"Wrote compact database to {destination}" if destination else "Database compacted.")
