import json

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from archivebox.config.common import is_sensitive_config_key
from archivebox.machine.models import ConfigSet, PROCESS_ENV_KEYS, Process
from archivebox.misc.db import sqlite_immediate_transaction_mode


class Command(BaseCommand):
    help = "Share identical environment variables across exited hooks without changing Process.env."

    def handle(self, *args, **options):
        # Bound each page by the primary key before filtering by status. This
        # avoids repeatedly sorting all exited hooks in a large collection.
        ids = Process.objects.order_by("pk").values_list("pk", flat=True)
        remaining = ids
        hooks = Process.objects.filter(process_type="hook", status="exited", config_set__isnull=True)
        count = 0
        while page := list(remaining[:100]):
            remaining = ids.filter(pk__gt=page[-1])
            rows = dict(hooks.filter(pk__in=page).values_list("pk", "env"))
            rows = {pk: env for pk, env in rows.items() if isinstance(env, dict) and env}
            if len(rows) < 2:
                continue

            # Historical rows contain the exported env, not the original
            # Machine or Crawl settings. Never infer those from current values.
            first = next(iter(rows.values()))
            shared = {k: v for k, v in first.items() if k not in PROCESS_ENV_KEYS and not is_sensitive_config_key(k)}
            for env in rows.values():
                shared = {
                    k: v
                    for k, v in shared.items()
                    if k in env and (v == env[k] if isinstance(v, str) else json.dumps(v) == json.dumps(env[k]))
                }
            # A UUID per row plus the new ConfigSet has to fit in the savings.
            if (len(rows) - 1) * len(json.dumps(shared)) <= 128 * len(rows) + 512:
                continue
            overrides = {pk: {k: v for k, v in env.items() if k not in shared} for pk, env in rows.items()}
            Process.current()
            with sqlite_immediate_transaction_mode(hooks.db), transaction.atomic(using=hooks.db):
                # Recheck after acquiring the write lock. Another command may
                # have finished this page while we compared the environments.
                current = dict(hooks.select_for_update().filter(pk__in=rows).values_list("pk", "env"))
                if current.keys() != rows.keys() or any(json.dumps(current[pk]) != json.dumps(env) for pk, env in rows.items()):
                    raise CommandError("Process.env changed during compaction. Run compact_process_env again.")
                saved = ConfigSet.objects.create(created_from_label="Process.env", config=shared)
                if saved.get_config() != shared:
                    raise CommandError("ConfigSet differs from Process.env")
                for pk, env in overrides.items():
                    hooks.filter(pk=pk).update(config_set=saved, env=env)
            count += len(rows)
        self.stdout.write(f"Updated {count} exited hooks.")
