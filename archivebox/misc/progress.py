"""Interactive progress and periodic maintenance updates for redirected output."""

import logging
import re
import sys
from contextlib import ExitStack, contextmanager, suppress
from contextvars import ContextVar
from datetime import timedelta
from threading import Event, Thread
from time import monotonic

from rich.live import Live
from rich.progress import BarColumn, Progress, SpinnerColumn, TextColumn
from rich.table import Column

# Django calls RunPython without a reporter argument. The foreground runner
# also carries the caller's context into each asynchronous snapshot task.
current_progress: ContextVar["MigrationProgress | None"] = ContextVar("current_progress", default=None)


def migration_remaining(done, total, elapsed):
    """A missing or exhausted estimate cannot predict completion."""
    if total and 0 < done < total and elapsed > 0:
        return max(1, round(elapsed * (total - done) / done))
    return None


class MigrationProgress:
    def __init__(self, label: str, total: int | None = None, unit: str = ""):
        self.live: Live | None = None
        self.layouts = {}
        self.unit = unit
        self.reset(label, total)

    def reset(self, label, total=None):
        self.label = label
        self.total = total
        self.done = 0
        self.started = monotonic()

    def start(self, stack, report_interval):
        from archivebox.config.django import CONFIG

        # SHOW_PROGRESS defaults to stdout.isatty(). Redirected commands
        # still need status lines even though animation is off by default.
        if CONFIG.SHOW_PROGRESS and (sys.stderr.isatty() or sys.stdout.isatty()):
            from abx_dl.cli import ProgressConsole

            stream = sys.stderr if sys.stderr.isatty() else sys.stdout
            console = ProgressConsole(file=stream, highlight=False)
            if console.is_interactive:
                self.start_live(console)
                return True
        elif sys.stdout.isatty() and sys.stderr.isatty():
            return False

        stop = Event()
        stack.callback(stop.set)
        Thread(target=self.report, args=(stop, report_interval), daemon=True).start()
        return True

    def start_live(self, console):
        # Leave enough room for million-row counts and ETA in an 80-column
        # terminal, and give the bar more space for shorter snapshot labels.
        description = Column(no_wrap=True, overflow="ellipsis", ratio=2 if self.unit else 3)
        self.bar = Progress(
            SpinnerColumn(),
            TextColumn("{task.description}", markup=False, table_column=description),
            BarColumn(bar_width=None, complete_style="cyan", table_column=Column(ratio=1)),
            TextColumn("{task.fields[percent]}", style="progress.percentage", table_column=Column(no_wrap=True)),
            console=console,
            expand=True,
        )
        self.task = self.bar.add_task("", total=100, percent="")
        # Keep redirected output on its original stream. Rich redraws around
        # terminal log lines and only formats counters at display frequency.
        self.live = Live(
            console=console,
            get_renderable=self.render,
            transient=True,
            refresh_per_second=8,
            redirect_stdout=sys.stdout.isatty(),
            redirect_stderr=sys.stderr.isatty(),
        )
        try:
            self.live.start(refresh=True)
        except Exception:
            with suppress(Exception):
                self.live.stop()
            self.live = None
            raise

    def sample(self):
        return self.label, self.done, self.total, self.unit, self.started

    def status(self):
        self.estimated = False
        label, done, total, unit, started = self.sample()
        elapsed = monotonic() - started
        if (total or done) == 1:
            unit = {"entries": "entry", "processes": "process", "rows verified": "row verified"}.get(unit, unit.removesuffix("s"))
        # An optimizer estimate may be stale. Keep counting past it
        # without claiming completion or showing a negative ETA.
        if total and not (self.estimated and done >= total):
            label = f"{label} {done:,}/{'~' if self.estimated else ''}{total:,} {unit}"
            percent = min(100, 100 * done / total)
            text = f"~{int(percent):2}%" if self.estimated else f"{int(percent):3}%"
            if not self.live:
                label += f" ({text.replace(' ', '')})"
            if done >= 250 and (remaining := migration_remaining(done, total, elapsed)):
                eta = str(timedelta(seconds=remaining)).removeprefix("0:")
                label += f"  ETA {eta}"
        else:
            if unit:
                label += f" {done:,} {unit}"
            # A single statement can run indefinitely. Never claim it
            # finished (or impose a deadline) based on time alone.
            if done >= 250 and unit and unit != "VM steps" and elapsed > 0:
                label += f"  {done / elapsed:,.0f}/s"
            # Unknown work has no meaningful percentage. Pulse until the
            # next measured batch instead of inferring progress from time.
            percent = 0
            text = str(timedelta(seconds=int(elapsed)))
        return label, percent, text

    def report(self, stop, interval):
        # A single execute() can block the foreground thread for minutes.
        # Sample its counters independently, without running SQL on this thread.
        started = monotonic()
        while not stop.wait(interval):
            with suppress(Exception):
                # Keep one elapsed clock across migrations and batches.
                label, _, _ = self.status()
                elapsed = timedelta(seconds=int(monotonic() - started))
                print(f"[{elapsed}] {label}", file=sys.stderr, flush=True)

    def render(self):
        with suppress(Exception):
            label, percent, text = self.status()
            if self.bar.finished and percent < 100:
                self.bar.reset(self.task)
            self.bar.tasks[0].total = 100 if text.endswith("%") else None
            self.bar.update(self.task, description=label, completed=percent, percent=text)
        return self.bar


class _ReadRows:
    """Count rows delivered by a cursor, without retaining any row values."""

    def __init__(self, progress, table, cursor, page_key, full_table):
        self.progress = progress
        self.table = table
        self.factory = cursor.row_factory
        self.page_key = page_key
        self.full_table = full_table
        self.done = 0
        self.started = monotonic()
        self.total = progress.estimates.get(table) if full_table else None
        self.estimated = bool(self.total)
        previous = progress.read
        if page_key and previous and previous.page_key == page_key and not full_table:
            self.done = previous.done
            self.started = previous.started
            self.total = previous.total
            self.estimated = previous.estimated
            # Only the second page proves this is a scan rather than a
            # one-off LIMIT. Count once if SQLite can use a covering index.
            # Keep redirected runs on existing optimizer stats and counters.
            if progress.live and previous.full_table and self.factory is None:
                query = f'SELECT COUNT(*) FROM "{table}"'
                with suppress(Exception):
                    plan = cursor.connection.execute("EXPLAIN QUERY PLAN " + query).fetchone()
                    if plan and "COVERING INDEX" in plan[-1]:
                        self.total = cursor.connection.execute(query).fetchone()[0]
                        self.estimated = False

    def __call__(self, cursor, row=None):
        # SQLite passes the assembled tuple. Psycopg asks once for a row
        # maker and supplies sequences of values to it as it fetches.
        if row is None:
            return self.postgres_row
        self.advance()
        return row

    def postgres_row(self, values):
        self.advance()
        return tuple(values)

    def advance(self):
        self.done += 1
        # A point lookup inside a backfill must not replace the outer scan.
        if self.progress.read is not self and (self.done >= 2 or (self.page_key and not self.progress.read)):
            self.progress.read = self


class DatabaseProgress(MigrationProgress):
    """Observe reads and writes on the migration thread. Rendering never runs SQL."""

    statement = None
    steps = 0
    postgres_sample = None
    read = None
    migration = ""
    step = steps_total = 0
    plan_started = 0.0

    def status(self):
        label, percent, text = super().status()
        if self.steps_total and self.step:
            label = f"{self.step}/{self.steps_total} {label}"
        return label, percent, text

    def observe_cursor(self, sql, cursor, vendor):
        # Attach only to this query's default cursor. Reusing a cursor for
        # another statement must not count RETURNING rows or stack callbacks.
        if isinstance(cursor.row_factory, _ReadRows):
            cursor.row_factory = cursor.row_factory.factory
        if self.unit or not sql[:20].lstrip().upper().startswith("SELECT"):
            return
        match = re.search(r'\bFROM\s+"?(\w+)"?', sql[:4096], re.I)
        if not match:
            return
        table = match[1]
        if table.startswith(("sqlite_", "pg_", "django_")):
            return
        if vendor == "postgresql":
            from psycopg.rows import tuple_row

            if cursor.row_factory is not tuple_row:
                return
        elif vendor != "sqlite" or cursor.row_factory is not None:
            return
        tail = sql[match.end() :].upper()
        # A foreground ownership check can read from the very table being
        # migrated. Only combine pages with the same projection and ordering.
        if re.search(r"\bLIMIT 1\s*$", tail):
            return
        _, ordered, order = tail.rpartition(" ORDER BY ")
        page_key = hash((sql[: match.end()], order.partition(" LIMIT ")[0])) if ordered and " LIMIT " in order else None
        full_table = not re.search(r"\b(?:WHERE|JOIN|GROUP BY|UNION|OFFSET)\b", tail)
        cursor.row_factory = _ReadRows(self, table, cursor, page_key, full_table)

    def sql(self, execute, sql, params, many, context):
        # An explicitly counted migration doesn't need another row callback.
        if self.unit and self.done:
            return execute(sql, params, many, context)
        with suppress(Exception):
            self.observe_cursor(sql, context["cursor"].cursor, context["connection"].vendor)
        self.steps = 0
        self.statement = sql, monotonic()
        try:
            result = execute(sql, params, many, context)
            with suppress(Exception):
                if (
                    not self.unit
                    and sql[:12].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
                    and "django_migrations" not in sql[:60]
                ):
                    self.done += max(0, context["cursor"].rowcount)
            return result
        finally:
            self.statement = None

    def sqlite_progress(self):
        # SQLite treats a nonzero return or callback exception as cancellation.
        # Keep rendering, SQL and other fallible work out of this callback.
        self.steps += 100_000
        return 0

    def sample(self):
        statement = self.statement
        if statement is None or monotonic() - statement[1] < 0.1:
            if self.unit:
                return super().sample()
            if read := self.read:
                label = f"{self.label} {read.table}" if self.migration else self.label
                self.estimated = read.estimated
                return label, read.done, read.total, "rows", read.started
            return self.label, self.done, None, "rows" if self.done else "", self.started
        sql, started = statement
        # Only display identifiers, never user values or a full SQL string.
        prefix = sql[:512].strip()
        verb = prefix.split(None, 1)[0].upper()
        if re.match(r"CREATE (?:UNIQUE )?INDEX", prefix, re.I):
            verb = "Indexing"
        else:
            verb = {"ALTER": "Altering", "INSERT": "Copying", "SELECT": "Reading", "UPDATE": "Updating", "PRAGMA": "Checking"}.get(
                verb,
                verb,
            )
        match = re.search(r'\b(?:ON|INTO|TABLE|UPDATE|FROM)\s+(?:IF NOT EXISTS )?"?([\w.]+)', prefix, re.I)
        table = match[1].removeprefix("new__") if match else ""
        label = f"{self.label} {verb} {table}".rstrip()
        sample = self.postgres_sample
        if sample and sample[0] is statement:
            _, phase, done, total, unit = sample
            phase = phase.removeprefix("building index: ")
            if not self.live:
                return f"{label} {phase}", done, total, unit, started
            if phase.startswith("sorting") and total and not done:
                return f"Sorting {table} {total:,} rows", 0, None, "", started
            return phase if total else f"{table} {phase}", done, total, unit, started
        steps = self.steps
        if steps:
            # The VM reports approximate instructions, not rows. Keep the
            # actual work visible even on an 80-column terminal.
            return (f"{verb} {table}".strip() if self.live else label), steps, None, "VM steps", started
        return label, 0, None, "", started

    def observe_migration(self, pid, stop, lock_file=None):
        # PostgreSQL cannot run a second query on a busy connection. Connect
        # lazily only for slow supported statements. A failed observer retires
        # independently and never holds up migration completion or shutdown.
        from archivebox.misc.db import _psycopg_connect

        with suppress(Exception), ExitStack() as stack:
            observer = None
            offset = lock_file.tell() if lock_file else None
            while not stop.wait(0.5 if self.live else 1):
                if self.migration:
                    _, done, total, unit, started = self.sample()
                    elapsed = int(monotonic() - started)
                    if unit not in ("bytes", "blocks", "VM steps"):
                        unit = "rows"
                    counters = f"{elapsed} {done} {total or 0} {unit.replace(' ', '_')}"
                    plan = f" {self.step}/{self.steps_total} {int(monotonic() - self.plan_started)}" if self.steps_total else ""
                    sample = f"{counters} {self.migration}{plan}"
                    if lock_file:
                        # Keep the owner line intact. Only the kernel lock
                        # makes this sample visible, including after SIGKILL.
                        lock_file.seek(offset)
                        lock_file.write(sample.ljust(160))
                        lock_file.flush()
                    elif pid:
                        if observer is None:
                            observer = stack.enter_context(_psycopg_connect())
                            observer.autocommit = True
                        # PostgreSQL limits application_name to 63 bytes. Fall
                        # back to the CLI's app.number for long migration names.
                        info = f"abx:{pid} {sample}"
                        if len(info.encode()) > 63:
                            info = f"abx:{pid} {counters} {self.label}{plan}"
                            if len(info.encode()) > 63:
                                info = f"abx:{pid} {counters} {self.label}"
                        observer.execute("SELECT set_config('application_name', %s, false)", (info,))
                statement = self.statement
                if not pid or not statement:
                    continue
                sql, started = statement
                if monotonic() - started < 0.4:
                    continue
                if re.match(r"\s*(?:CREATE (?:UNIQUE )?INDEX|REINDEX)\b", sql, re.I):
                    query = """SELECT phase, blocks_done, blocks_total, tuples_done, tuples_total
                               FROM pg_stat_progress_create_index WHERE pid = %s"""
                elif re.match(r"\s*COPY\b", sql, re.I):
                    query = """SELECT 'COPY', bytes_processed, bytes_total, tuples_processed, 0
                               FROM pg_stat_progress_copy WHERE pid = %s"""
                else:
                    continue
                if observer is None:
                    observer = stack.enter_context(_psycopg_connect())
                    observer.autocommit = True
                if row := observer.execute(query, (pid,)).fetchone():
                    phase, done, total, tuples, tuple_total = row
                    unit = "bytes" if phase == "COPY" else "blocks"
                    if tuple_total or not total:
                        done, total, unit = tuples, tuple_total, "rows"
                    self.postgres_sample = statement, phase, done, total, unit

    @contextmanager
    def observe(self, connection):
        from archivebox.misc.db import approximate_row_counts

        with ExitStack() as stack:
            self.estimates = approximate_row_counts(connection)
            raw = None
            with suppress(Exception):
                raw = connection.connection
                lock_file = getattr(connection, "_migration_file", None)
                if connection.vendor == "sqlite":
                    raw.set_progress_handler(self.sqlite_progress, 100_000)
                if lock_file or connection.vendor == "postgresql":
                    stop = Event()
                    stack.callback(stop.set)
                    pid = None if lock_file else raw.info.backend_pid
                    Thread(target=self.observe_migration, args=(pid, stop, lock_file), daemon=True).start()
                stack.enter_context(connection.execute_wrapper(self.sql))
            try:
                yield
            finally:
                if raw is not None and connection.vendor == "sqlite":
                    with suppress(Exception):
                        raw.set_progress_handler(None, 0)


@contextmanager
def migration_progress(label, total=None, unit="", *, database=False, report_interval=30):
    progress = (DatabaseProgress if database else MigrationProgress)(label, total, unit)

    # RichHandler has its own console. Keep noisy per-snapshot lifecycle
    # messages in the normal log file while the terminal shows their count.
    def show_log(record):
        return (
            current_progress.get() is not progress or record.levelno >= logging.WARNING or not record.name.startswith("archivebox.workers.")
        )

    with ExitStack() as stack:
        active = False
        try:
            with suppress(Exception):
                active = progress.start(stack, report_interval)
            if not active:
                yield progress
                return
            with suppress(Exception):
                if progress.live and sys.stderr.isatty():
                    handler = logging.getHandlerByName("default")
                    if handler:
                        handler.addFilter(show_log)
                        stack.callback(handler.removeFilter, show_log)
            token = current_progress.set(progress)
            stack.callback(current_progress.reset, token)
            if isinstance(progress, DatabaseProgress):
                from django.db import connection

                stack.enter_context(progress.observe(connection))
            yield progress
            if isinstance(progress, DatabaseProgress) and progress.read and not progress.migration:
                progress.read.total = progress.read.done
                progress.read.estimated = False
        finally:
            if progress.live:
                with suppress(Exception):
                    progress.live.stop()


def observe_layout(source, version):
    """Save only versions encountered by an existing scan, never a file list."""
    progress = current_progress.get()
    if not progress or not version:
        return
    seen = progress.layouts.setdefault(source, set())
    if version not in seen:
        from django.core.cache import caches

        seen.add(version)
        # Status is disposable and must never decide whether to move a file.
        with suppress(OSError, ValueError):
            ordered = sorted(seen, key=lambda item: tuple(map(int, item.split("."))))
            caches["progress"].set(f"layout:{source}", "–".join(dict.fromkeys((ordered[0], ordered[-1]))), timeout=None)


def track(iterable, label, total=None, unit="snapshots"):
    with migration_progress(label, total, unit) as progress:
        for item in iterable:
            yield item
            progress.done += 1


def migration_rows(rows, total, unit):
    """Report the existing source count, without another table scan."""
    progress = current_progress.get()
    if progress is None:
        yield from rows
        return
    previous = progress.total, progress.unit, progress.done, progress.started
    progress.total, progress.unit, progress.done, progress.started = total, unit, 0, monotonic()
    # Legacy table copies print durable batch checkpoints unless a live
    # bar is drawing. Keep those lines in pipes alongside periodic reports.
    token = current_progress.set(None) if not progress.live else None
    try:
        for row in rows:
            yield row
            progress.done += 1
        if total and progress.live:
            with suppress(Exception):
                progress.live.refresh()
    finally:
        if token is not None:
            current_progress.reset(token)
        progress.total, progress.unit, progress.done, progress.started = previous
