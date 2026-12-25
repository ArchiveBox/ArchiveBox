"""Use the same progress reporter for init, update and manage migrate."""

from contextlib import suppress
from time import monotonic

from django.apps import apps
from django.core.management.commands.migrate import Command as Migrate
from django.db.models.signals import pre_migrate

from archivebox.misc.progress import DatabaseProgress, current_progress, migration_progress


class Command(Migrate):
    def handle(self, *args, **options):
        if not options["verbosity"] or options["plan"] or options["check_unapplied"]:
            return super().handle(*args, **options)
        with migration_progress("Applying migrations", database=True) as progress:
            # Rich owns the TTY. Preserve Django's flushed lines in logs.
            if progress.live and options["verbosity"] == 1:
                options["verbosity"] = 0

            # Django has already resolved squashes and migration targets.
            # Reuse its plan once instead of building a second migration graph.
            def capture_plan(sender, plan, **kwargs):
                if isinstance(progress, DatabaseProgress) and current_progress.get() is progress:
                    progress.steps_total = len(plan)
                    progress.plan_started = monotonic()

            sender = apps.get_app_config("core")
            pre_migrate.connect(capture_plan, sender=sender)
            try:
                return super().handle(*args, **options)
            finally:
                pre_migrate.disconnect(capture_plan, sender=sender)

    def migration_progress_callback(self, action, migration=None, fake=False):
        progress = current_progress.get()
        if isinstance(progress, DatabaseProgress) and migration:
            if action in ("apply_start", "unapply_start"):
                progress.step += 1
                progress.read = None
                progress.reset(f"{migration.app_label}.{migration.name.split('_')[0]}")
                progress.migration = f"{migration.app_label}.{migration.name}"
            elif progress.live:
                with suppress(Exception):
                    progress.live.refresh()
        super().migration_progress_callback(action, migration, fake)
