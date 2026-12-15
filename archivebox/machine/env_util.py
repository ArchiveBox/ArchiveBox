__package__ = "archivebox.machine"

import json
import re
import shlex
from typing import Any


SENSITIVE_ENV_KEY_PARTS = ("KEY", "TOKEN", "SECRET")
SHELL_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def stringify_env_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "True" if value else "False"
    return json.dumps(value, separators=(",", ":"))


def is_redacted_env_key(key: str) -> bool:
    upper_key = str(key or "").upper()
    return any(part in upper_key for part in SENSITIVE_ENV_KEY_PARTS)


def redact_env(env: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(env, dict):
        return {}
    return {str(key): value for key, value in env.items() if key is not None and not is_redacted_env_key(str(key))}


def env_to_dotenv_text(env: dict[str, Any] | None) -> str:
    redacted_env = redact_env(env)
    return "\n".join(
        f"{key}={shlex.quote(stringify_env_value(value))}"
        for key, value in sorted(redacted_env.items())
        if value is not None and SHELL_ENV_KEY_RE.fullmatch(str(key))
    )


def env_to_shell_exports(env: dict[str, Any] | None) -> str:
    redacted_env = redact_env(env)
    return " ".join(
        f"{key}={shlex.quote(stringify_env_value(value))}"
        for key, value in sorted(redacted_env.items())
        if value is not None and SHELL_ENV_KEY_RE.fullmatch(str(key))
    )


def migrate_process_env(*, batch_size=100, wait_for_turn=None) -> int:
    """Move saved environments to ConfigSet without consulting today's config."""
    import time

    from django.db import connection, transaction
    from django.db.models import Case, JSONField, TextField, When
    from django.db.models.functions import Cast
    from archivebox.config.common import is_sensitive_config_key
    from archivebox.machine.models import ConfigSet, Process, PROCESS_ENV_KEYS
    from archivebox.misc.db import sqlite_immediate_transaction_mode

    # Bound reads by the primary key before testing status. Filtering the
    # whole queryset by status can make SQLite sort millions of rows per page.
    # Keep the exact database text for the compare-and-swap below, including
    # old SQLite rows whose JSON whitespace differs from Django's encoder.
    pending = Case(
        When(status="exited", config_set_id__isnull=True, then=Cast("env", TextField())),
        output_field=TextField(),
    )
    processes = Process.objects.order_by("pk").values_list("pk", "process_type", pending)
    remaining = processes
    pk_field = Process._meta.pk
    env_field = Process._meta.get_field("env")
    assert isinstance(env_field, JSONField)
    count = scanned = 0
    recent = {}
    report_at = time.monotonic()
    while page := list(remaining[: max(1, min(batch_size, 100))]):
        remaining = processes.filter(pk__gt=page[-1][0])
        if time.monotonic() >= report_at:
            if wait_for_turn:
                wait_for_turn()
            print(f"[*] Process.env migrated {count:,} of {scanned:,} scanned", flush=True)
            report_at = time.monotonic() + 5
        scanned += len(page)
        # Nearby hooks usually share most of their environment. Start a new
        # group when nothing is shared, including for a single old Process.
        groups = []
        for pk, kind, raw in sorted(page, key=lambda row: row[1]):
            if not raw or raw == "{}":
                continue
            env = json.loads(raw)
            if not isinstance(env, dict):
                raise RuntimeError(f"Invalid Process.env for {pk}")
            shared = {}
            if groups and groups[-1][0] == kind:
                shared = {
                    k: v
                    for k, v in groups[-1][1].items()
                    if k in env and (env[k] == v if isinstance(v, str) else json.dumps(env[k]) == json.dumps(v))
                }
            if not shared:
                shared = {k: v for k, v in env.items() if k not in PROCESS_ENV_KEYS and not is_sensitive_config_key(k)}
                if not shared:
                    continue
                groups.append((kind, shared, []))
            _, _, rows = groups[-1]
            groups[-1] = (kind, shared, rows)
            rows.append((pk, raw, env))

        if not groups:
            continue
        # Register the writer before taking the SQLite write lock. Updating
        # by id and original env keeps concurrent or resumed runs lossless.
        Process.current()
        for _, shared, rows in groups:
            # Reuse shared values across page boundaries, while bounding memory
            # independently of collection size. Never grow or edit a saved row.
            key = json.dumps(shared, sort_keys=True)
            updates = [
                (
                    env_field.get_db_prep_save({k: v for k, v in env.items() if k not in shared}, connection),
                    pk_field.get_db_prep_value(pk, connection),
                    raw,
                )
                for pk, raw, env in rows
            ]
            with sqlite_immediate_transaction_mode(connection.alias), transaction.atomic(), connection.cursor() as cursor:
                saved = recent.get(key)
                if saved is None:
                    saved = ConfigSet.objects.create(created_from_label="Process.env", config=shared)
                config_id = saved._meta.pk.get_db_prep_value(saved.pk, connection)
                cursor.executemany(
                    "UPDATE machine_process SET config_set_id = %s, env = %s "
                    "WHERE id = %s AND config_set_id IS NULL AND status = 'exited' AND CAST(env AS text) = %s",
                    [(config_id, *params) for params in updates],
                )
                if cursor.rowcount != len(rows):
                    raise RuntimeError("Process.env changed during migration. Run archivebox update --migrate-only again.")
                # Verify the stored values before committing the batch. JSON
                # comparison distinguishes booleans, numbers and nulls.
                stored = Process.objects.filter(pk__in=[pk for pk, _, _ in rows], config_set=saved)
                overrides = dict(stored.values_list("pk", "env"))
                inherited = saved.get_config()
                for pk, _, env in rows:
                    if json.dumps(inherited | overrides[pk], sort_keys=True) != json.dumps(env, sort_keys=True):
                        raise RuntimeError(f"Process.env mismatch for {pk}")
            if len(recent) >= 128 and key not in recent:
                recent.pop(next(iter(recent)))
            recent[key] = saved
            count += len(rows)
    return count
