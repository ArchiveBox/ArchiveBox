"""Use the same progress reporter for init, update and manage migrate."""

from contextlib import suppress

from django.core.management.commands.migrate import Command as Migrate

from archivebox.misc.progress import current_progress, migration_progress


class Command(Migrate):
    def handle(self, *args, **options):
        if not options["verbosity"] or options["plan"] or options["check_unapplied"]:
            return super().handle(*args, **options)
        with migration_progress("Applying migrations", database=True) as progress:
            # Rich owns the TTY. Preserve Django's flushed lines in logs.
            if progress.live and options["verbosity"] == 1:
                options["verbosity"] = 0
            return super().handle(*args, **options)

    def migration_progress_callback(self, action, migration=None, fake=False):
        progress = current_progress.get()
        if progress and migration:
            if action in ("apply_start", "unapply_start"):
                progress.read = None
                progress.reset(f"{migration.app_label}.{migration.name.split('_')[0]}")
                progress.migration = f"{migration.app_label}.{migration.name}"
            elif progress.live:
                with suppress(Exception):
                    progress.live.refresh()
        super().migration_progress_callback(action, migration, fake)
