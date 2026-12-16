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


def migrate_process_env(*, batch_size=500, wait_for_turn=None) -> int:
    """Move saved environments to ConfigSet without consulting today's config."""
    import time
    from contextlib import suppress
    from functools import lru_cache

    from django.db import connection, transaction
    from pydantic import TypeAdapter, ValidationError

    from archivebox.config.common import is_sensitive_config_key
    from archivebox.machine.models import ConfigSet, Process, PROCESS_ENV_KEYS
    from archivebox.misc.db import approximate_row_counts, sqlite_immediate_transaction_mode
    from archivebox.misc.progress import current_progress

    # SQLite stores Process in rowid order. Walking the UUID index instead
    # requires a second lookup for every row, even on a repeat migration.
    sqlite = connection.vendor == "sqlite"
    progress = current_progress.get()
    if progress:
        # Every row is scanned, including empty environments and resumed rows.
        # SQLite counts the narrow covering index. Avoid a full PostgreSQL scan.
        if sqlite:
            with suppress(Exception):
                progress.total = Process.objects.count()
        else:
            progress.total = approximate_row_counts(connection).get("machine_process")
            progress.estimated = True
    key = "rowid" if sqlite else "id"
    table = "machine_process NOT INDEXED" if sqlite else "machine_process"
    # Four bind parameters per row. Respect the backend's statement limit.
    limit = connection.features.max_query_params or 65535
    page_size = max(1, min(batch_size, limit // 4))
    # Most hook environments are string dictionaries with the same keys and
    # values. Pydantic's JSON parser reuses those strings across rows. Older
    # records can contain typed JSON, including nested numbers and booleans.
    strings = TypeAdapter(dict[str, str])
    count = scanned = 0
    recent = {}
    sensitive = lru_cache(maxsize=2048)(is_sensitive_config_key)
    last = None
    report_at = time.monotonic()
    while True:
        # Advance only after committing or skipping the previous page. Never
        # expose the page or its environment values to the display thread.
        if progress:
            progress.done = scanned
        with connection.cursor() as cursor:
            where = f"WHERE {key} > %s" if last is not None else ""
            cursor.execute(
                f"SELECT {key}, process_type, CASE WHEN config_set_id IS NULL AND status = 'exited' "
                f"THEN CAST(env AS text) END FROM {table} {where} ORDER BY {key} LIMIT %s",
                [last, page_size] if last is not None else [page_size],
            )
            page = cursor.fetchall()
        if not page:
            if progress:
                progress.total = scanned
                progress.estimated = False
            return count
        last = page[-1][0]
        if time.monotonic() >= report_at:
            if wait_for_turn:
                wait_for_turn()
            if not progress:
                print(f"[*] Process.env migrated {count:,} of {scanned:,} scanned", flush=True)
            report_at = time.monotonic() + 5
        scanned += len(page)

        # PATH separates tool installations, and only some hooks use Chrome.
        # Mixing them drops the largest shared values from the intersection.
        # Grouping by every exported key would split even one-off overrides.
        groups = {}
        identical = {}
        for pk, kind, raw in page:
            if not raw or raw == "{}":
                continue
            try:
                env = strings.validate_json(raw, strict=True)
            except ValidationError:
                env = json.loads(raw)
                copies = [(pk, raw, {})]
            else:
                # Repeated hooks often differ only in paths and context. Use the
                # key order to find a candidate, then compare every other value
                # before reusing its split. Typed JSON must distinguish False/0.
                inline = {k: env.pop(k) for k in PROCESS_ENV_KEYS if k in env}
                layout = (kind, tuple(env))
                seen = identical.get(layout)
                if seen is not None and seen[0] == env:
                    seen[1].append((pk, raw, inline))
                    continue
                copies = [(pk, raw, inline)]
                identical[layout] = (env, copies)
            if not isinstance(env, dict):
                raise RuntimeError(f"Invalid Process.env for {pk}")
            group = (kind, str(env.get("PATH", "")), "CHROME_ARGS" in env)
            if group in groups:
                shared, rows = groups[group]
                # Keep JSON types distinct, including false vs 0 and nested lists.
                common = {
                    k: v
                    for k, v in shared.items()
                    if k in env and (env[k] == v if isinstance(v, str) else json.dumps(env[k]) == json.dumps(v))
                }
                if common:
                    groups[group] = (common, rows)
                    rows.append((env, copies))
                    continue
                # Disjoint environments still need their own saved values.
                groups[(kind, pk)] = groups.pop(group)
            shared = {k: v for k, v in env.items() if k not in PROCESS_ENV_KEYS and not sensitive(k)}
            if shared:
                groups[group] = (shared, [(env, copies)])
        if not groups:
            continue

        # Prepare the overrides before taking the writer lock. Keep the original
        # text for a conditional update so a changed row rolls back the page.
        pending = []
        for shared, rows in groups.values():
            values = []
            for env, copies in rows:
                overrides = {k: v for k, v in env.items() if k not in shared}
                values.extend((pk, json.dumps(inline | overrides, separators=(",", ":")), raw) for pk, raw, inline in copies)
            pending.append((json.dumps(shared, sort_keys=True), shared, values))

        Process.current()
        with sqlite_immediate_transaction_mode(connection.alias), transaction.atomic(), connection.cursor() as cursor:
            params = []
            for signature, shared, values in pending:
                config_id = recent.get(signature)
                if config_id is None:
                    saved = ConfigSet.objects.create(created_from_label="Process.env", config=shared)
                    config_id = saved.pk.hex if sqlite else saved.pk
                    if len(recent) >= 512:
                        recent.pop(next(iter(recent)))
                    recent[signature] = config_id
                for pk, overrides, raw in values:
                    params.extend((pk, config_id, overrides, raw))

            # Both backends name unaliased VALUES columns column1, column2, ...
            # UPDATE FROM writes the entire page in one statement regardless
            # of how many distinct ConfigSets the hooks used.
            size = len(params) // 4
            placeholders = ",".join(["(%s,%s,%s,%s)"] * size)
            overrides_sql = "v.column3" if sqlite else "v.column3::jsonb"
            cursor.execute(
                f"UPDATE machine_process SET config_set_id = v.column2, env = {overrides_sql} "
                f"FROM (VALUES {placeholders}) AS v WHERE machine_process.{key} = v.column1 "
                "AND config_set_id IS NULL AND status = 'exited' AND CAST(env AS text) = v.column4",
                params,
            )
            if cursor.rowcount != size:
                raise RuntimeError("Process.env changed during migration. Run archivebox update --migrate-only again.")
            count += size
