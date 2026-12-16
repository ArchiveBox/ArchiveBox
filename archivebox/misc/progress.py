"""One transient download-style progress bar for foreground maintenance."""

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


class MigrationProgress:
    def __init__(self, label: str, total: int | None = None, unit: str = ""):
        self.label = label
        self.total = total
        self.estimated = False
        self.unit = unit
        self.done = 0
        self.started = monotonic()
        self.live: Live | None = None

    def start(self):
        from archivebox.config.django import CONFIG

        if not CONFIG.SHOW_PROGRESS or not (sys.stderr.isatty() or sys.stdout.isatty()):
            return
        from abx_dl.cli import ProgressConsole

        stream = sys.stderr if sys.stderr.isatty() else sys.stdout
        console = ProgressConsole(file=stream, highlight=False)
        if not console.is_interactive:
            return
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
        self.live.start(refresh=True)

    def sample(self):
        return self.label, self.done, self.total, self.unit, self.started

    def render(self):
        with suppress(Exception):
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
                if 250 <= done < total:
                    remaining = elapsed * (total - done) / done
                    eta = str(timedelta(seconds=max(1, round(remaining)))).removeprefix("0:")
                    label += f"  ETA {eta}"
            else:
                if unit:
                    label += f" {done:,} {unit}"
                # A single statement can run indefinitely. Never claim it
                # finished (or impose a deadline) based on time alone.
                if done >= 250 and unit and unit != "VM steps" and elapsed > 0:
                    label += f"  {done / elapsed:,.0f}/s"
                percent = 100 * elapsed / (elapsed + 10)
                text = f"~{int(percent):2}%"
            if self.bar.finished and percent < 100:
                self.bar.reset(self.task)
            self.bar.update(self.task, description=label, completed=percent, percent=text)
        return self.bar


class DatabaseProgress(MigrationProgress):
    """Sample the statement in flight, never execute SQL on its connection."""

    statement = None
    steps = 0
    postgres_sample = None

    def sql(self, execute, sql, params, many, context):
        # A grouped query can spend minutes finding the first row. Keep its
        # database signal until the Python loop has a count of its own.
        if self.unit and self.done:
            return execute(sql, params, many, context)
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
            if phase.startswith("sorting") and total and not done:
                return f"Sorting {table} {total:,} rows", 0, None, "", started
            return phase if total else f"{table} {phase}", done, total, unit, started
        steps = self.steps
        if steps:
            # The VM reports approximate instructions, not rows. Keep the
            # actual work visible even on an 80-column terminal.
            return f"{verb} {table}".strip(), steps, None, "VM steps", started
        return label, 0, None, "", started

    def observe_postgres(self, pid, stop):
        # PostgreSQL cannot run a second query on a busy connection. Connect
        # lazily only for slow supported statements. A failed observer retires
        # independently and never holds up migration completion or shutdown.
        from archivebox.misc.db import _psycopg_connect

        with suppress(Exception), ExitStack() as stack:
            observer = None
            while not stop.wait(0.5):
                statement = self.statement
                if not statement:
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
        with ExitStack() as stack:
            if self.live:
                with suppress(Exception):
                    raw = connection.connection
                    if connection.vendor == "sqlite":
                        raw.set_progress_handler(self.sqlite_progress, 100_000)
                    elif connection.vendor == "postgresql":
                        stop = Event()
                        stack.callback(stop.set)
                        Thread(target=self.observe_postgres, args=(raw.info.backend_pid, stop), daemon=True).start()
                    stack.enter_context(connection.execute_wrapper(self.sql))
            try:
                yield
            finally:
                if self.live and connection.vendor == "sqlite":
                    with suppress(Exception):
                        raw.set_progress_handler(None, 0)


@contextmanager
def migration_progress(label, total=None, unit="", *, database=False):
    progress = (DatabaseProgress if database else MigrationProgress)(label, total, unit)

    # RichHandler has its own console. Keep noisy per-snapshot lifecycle
    # messages in the normal log file while the terminal shows their count.
    def show_log(record):
        return (
            current_progress.get() is not progress or record.levelno >= logging.WARNING or not record.name.startswith("archivebox.workers.")
        )

    handler = None
    try:
        try:
            progress.start()
        except Exception:
            if progress.live:
                with suppress(Exception):
                    progress.live.stop()
            progress.live = None
        with suppress(Exception):
            if progress.live and sys.stderr.isatty():
                handler = logging.getHandlerByName("default")
                if handler:
                    handler.addFilter(show_log)
        token = current_progress.set(progress if progress.live else None)
        try:
            yield progress
        finally:
            current_progress.reset(token)
    finally:
        if handler:
            with suppress(Exception):
                handler.removeFilter(show_log)
        if progress.live:
            with suppress(Exception):
                progress.live.stop()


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
    try:
        for row in rows:
            yield row
            progress.done += 1
        if total and progress.live:
            with suppress(Exception):
                progress.live.refresh()
    finally:
        progress.total, progress.unit, progress.done, progress.started = previous
