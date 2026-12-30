"""Plan one search against an already permission-filtered Snapshot queryset."""

from threading import Event
from typing import Any
import json
import logging
import math
import shutil
import subprocess
import sys
import time
import threading
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager, nullcontext
from contextvars import copy_context
from functools import cached_property
from itertools import batched, chain, islice
from pathlib import Path
from queue import Empty, Full, Queue
from subprocess import SubprocessError

from django.db import DatabaseError, connections
from django.core.exceptions import EmptyResultSet, FieldDoesNotExist, ValidationError
from django.db.models import Case, Count, Exists, OuterRef, Q, QuerySet, Value, When
from django.db.models.lookups import In
from django.db.models.sql import Query
from django.db.models.sql.where import WhereNode

from django_search_backends import normalize_search_backend_name

from archivebox.config.common import get_config
from archivebox.config.constants import CONSTANTS
from archivebox.core.tag_util import tag_assignments_matching
from archivebox.plugins.discovery import get_plugin_app, get_plugin_catalog, get_search_backends
from archivebox.plugins.host import plugin_command_env
from archivebox.search.backends import get_backend, iter_backend_content_ids
from django_search_query_language import Expr, Term, has_uppercase, leaves, literal_pattern, simplify, substring
from django_queryset_pagination.paginators import sql_predicate_cost
from archivebox.search.language import (
    OPERATORS,
    _CandidateRowPredicate,
    owner_predicate,
    parse,
    plugin_operators,
    recorded_path_contains,
    sql_bounds,
    sql_leaf,
    sql_predicate_bounds,
    tags_predicate,
    text_metadata,
    url_prefix_upper_bound,
    url_substring_hint,
)

logger = logging.getLogger(__name__)
PAGE_SIZE = 64
# External work is shared by every Boolean branch. Metadata-only queries remain
# ordinary lazy Django queries and never consume this file budget.
DISK_LIMITS = {"files": 96, "entries": 512, "bytes": 4 << 20}
MAX_SECONDS = 8.0
SCAN_SECONDS = 2.0
SEARCH_FALLBACK_CANDIDATES = 32
# Only external work competes for these slots. A missing or slow mounted drive
# must not block ordinary metadata searches or multiply disk load per browser.
EXTERNAL_SLOTS = threading.BoundedSemaphore(2)
INDEX_READERS = ThreadPoolExecutor(max_workers=2, thread_name_prefix="search-index")
# Share the ceiling across searches: sparse database reads can overlap I/O,
# without creating a new pool (and its connection caches) per query/operator.
SQL_READERS = ThreadPoolExecutor(max_workers=8, thread_name_prefix="search-sql")
STALL_SECONDS = 30.0
BUILTIN_TERMS = OPERATORS.keys() | {"word", "literal"}
OPERATOR_SCOPE_LIMIT = 65536
OPERATOR_RESULT_LIMIT = 256


@contextmanager
def prefetch_pages(pages, ready):
    # Keep at most one native page ahead. A paused SQL cursor or disconnected
    # browser never leaves a producer blocked on a full queue.
    iterator = iter(pages)
    future = INDEX_READERS.submit(copy_context().run, next, iterator, None)
    future.add_done_callback(lambda _: ready.set())

    def read():
        nonlocal future
        while True:
            if not future.done():
                # Yield control when another producer is ready, including a
                # SQL match while this socket is stalled. Empty batches carry
                # no evidence and are never published as search results.
                yield ()
                continue
            page = future.result()
            if page is None:
                return
            future = INDEX_READERS.submit(copy_context().run, next, iterator, None)
            future.add_done_callback(lambda _: ready.set())
            yield page

    try:
        yield read()
    finally:
        future.cancel()
        # Socket reads have a provider timeout. Do not stall a cancelled
        # request waiting for it, or close a generator while next() is running.
        if close := getattr(iterator, "close", None):
            future.add_done_callback(lambda _: close())


@contextmanager
def prefetch_sql(rows, stop_event, ready, *, scope=None, concurrency=None):
    """Read SQL on its owning thread with bounded buffering and cancellation."""
    stopped = threading.Event()
    pages = Queue(maxsize=2 * PAGE_SIZE)
    drivers = {}
    cursor = None
    workers = 1
    if scope is not None and sql_predicate_cost(rows.query)[0]:
        from django.conf import settings
        from archivebox.workers.resource_admission import resource_admission

        headroom = resource_admission.memory_headroom(
            minimum_free=settings.CONFIG.MEMORY_MIN_FREE,
            include_swap=False,
            respect_high=True,
        )
        # Two readers per effective CPU overlap disk waits. Reserve twice the
        # SQLite connection cache per reader for query state and result buffers.
        workers = max(1, min(SQL_READERS._max_workers, math.ceil(resource_admission.cpu_capacity()) * 2, headroom // (256 << 20)))
    minimum_window = PAGE_SIZE * (4 if workers > 1 else 1)
    window = minimum_window
    parallelism = 1
    finished = threading.Event()
    pending = set()
    errors = []
    state_lock = threading.RLock()
    input_lock = threading.Lock()
    context = copy_context()
    prepared = False
    exhausted = False
    input_counts = {}

    def materialize(expression) -> Any:
        # IN subqueries normally run once per SQL statement. Windowing must not
        # repeat a shared relation scan for every window. Keep only genuinely
        # small, independent results; large sets and correlated queries retain
        # their database plan instead of growing Python memory or bind lists.
        if isinstance(expression, _CandidateRowPredicate):
            indexed, point = expression.get_source_expressions()
            indexed = materialize(indexed)
            # Windows already bound snapshot candidates. Reuse a small shared
            # posting set, or use the operator's equivalent indexed point probe;
            # never rebuild a large global posting set for every input window.
            return materialize(point) if sql_predicate_cost(indexed)[1] else indexed
        if isinstance(expression, In) and isinstance(expression.rhs, Query) and not expression.rhs.get_external_cols():
            query = expression.rhs
            fields = (*query.values_select, *query.annotation_select)
            if len(fields) == 1 and query.model is not None:
                if sql_predicate_cost(query)[0]:
                    # LIMIT on matching output does not bound a sparse scan.
                    # Only prepare expensive shared sets from a bounded input
                    # relation; larger ones use their equivalent point probe.
                    # Counting a bounded primary-key projection reads no JSON.
                    if query.model not in input_counts:
                        inputs = query.model._base_manager.using(rows.db).order_by().values("pk")[: PAGE_SIZE * PAGE_SIZE + 1]
                        input_counts[query.model] = inputs.count()
                    if input_counts[query.model] > PAGE_SIZE * PAGE_SIZE:
                        return expression
                probe = QuerySet(model=query.model, query=query.clone(), using=rows.db).values_list(*fields, flat=True)
                values = list(probe[: PAGE_SIZE + 1])
                if len(values) <= PAGE_SIZE:
                    result = expression.copy()
                    result.rhs = values
                    return result
        if isinstance(expression, WhereNode):
            result = expression.clone()
            result.children = [materialize(child) for child in expression.children]
            return result
        if not isinstance(expression, Query) and hasattr(expression, "get_source_expressions"):
            result = expression.copy()
            result.set_source_expressions([materialize(child) for child in expression.get_source_expressions()])
            return result
        return expression

    def cancelled():
        return stopped.is_set() or (stop_event is not None and stop_event.is_set())

    def produce():
        nonlocal cursor, window, rows, scope, prepared, exhausted, parallelism
        connection = connections[rows.db]
        read_only = None
        driver = None
        buffered = False
        try:
            if cancelled():
                return
            connection.ensure_connection()
            driver = connection.connection
            with state_lock:
                drivers[id(driver)] = (driver, getattr(connection, "Database").Error)
            if connection.vendor == "sqlite":
                # This connection is private to a read-only search producer.
                # Cancellation also interrupts a sparse scan between matches.
                read_only = connection.connection.execute("PRAGMA query_only").fetchone()[0]
                connection.connection.execute("PRAGMA query_only=ON")
                connection.connection.set_progress_handler(lambda: int(cancelled()), 5000)
            # A sparse scan can take seconds to fill a batch. Buffer rows as
            # they arrive; the consumer assembles only what is already ready.
            current = rows
            timing = None
            if scope is not None:
                # Reserve disjoint input ranges before doing expensive work.
                # Completing a later range first must neither skip an earlier
                # range nor turn its unfinished membership into a negative.
                with input_lock:
                    if exhausted or cancelled():
                        return True
                    if not prepared:
                        rows = rows.all()
                        rows.query.where = materialize(rows.query.where)
                        scope = scope.all()
                        scope.query.where = materialize(scope.query.where)
                        if sql_predicate_cost(scope.query)[0]:
                            # Input discovery is only a necessary restriction.
                            # Keep small prepared sets, but never repeat an
                            # unbounded JSON scan to locate every input range.
                            # The exact rows query retains permissions/filters.
                            scope = rows.model._base_manager.using(rows.db).all()
                        prepared = True
                    current = rows
                    candidates = scope.order_by("pk")
                    if cursor is not None:
                        candidates = candidates.filter(pk__gt=cursor)
                        current = current.filter(pk__gt=cursor)
                    size = window
                    ids = list(candidates.values_list("pk", flat=True)[:size])
                    exhausted = len(ids) < size
                    if not ids:
                        return True
                    cursor = ids[-1]
                    current = current.filter(pk__lte=cursor)
                # Relation preparation and waiting for an input range are not
                # per-row work, so exclude them from adaptive slice timing.
                timing = time.monotonic(), time.thread_time(), size
            iterator = current.iterator(chunk_size=1)
            try:
                for row in iterator:
                    while not cancelled():
                        try:
                            pages.put(row, timeout=0.1)
                            ready.set()
                            break
                        except Full:
                            buffered = True
                    if cancelled():
                        return
            finally:
                iterator.close()
            if timing is not None:
                started, cpu_started, size = timing
                # Adapt by measured work, not field names. Cheap predicates
                # cover larger windows; costly JSON keeps short slices. Bound
                # growth and setup overhead while aiming for 100ms slices.
                elapsed = max(time.monotonic() - started, 0.001)
                with input_lock:
                    window = max(minimum_window, min(PAGE_SIZE * PAGE_SIZE, size * 4, int(size * 0.1 / elapsed)))
                # Start every operand with one reader. Extra readers help a
                # disk-bound scan, but make Python-backed SQL predicates fight
                # over the GIL and delay selective operands. Grow only after
                # observing substantial waits in actual work for this source.
                if elapsed >= 0.05 and time.thread_time() - cpu_started < elapsed / 2 and not buffered:
                    with state_lock:
                        parallelism = min(workers, parallelism + 1)
                return False
            return True
        except DatabaseError:
            # Disconnecting intentionally interrupts SQL. Preserve real query
            # errors while active without reporting cancellation as a failure.
            if not cancelled():
                raise
        finally:
            with state_lock:
                drivers.pop(id(driver), None)
            if read_only is not None and connection.connection is not None:
                # ArchiveBox pools physical SQLite connections across threads.
                # Return the original state so a later request neither inherits
                # this cancellation callback nor becomes accidentally read-only.
                connection.connection.set_progress_handler(None, 0)
                connection.connection.execute(f"PRAGMA query_only={read_only}")
            connection.close()

    def completed(done):
        with state_lock:
            pending.remove(done)
            if not done.cancelled():
                if error := done.exception():
                    errors.append(error)
                    stopped.set()
                elif not cancelled() and done.result() is False:
                    # Return each continuation to the shared queue so other
                    # searches/operators can run between bounded input slices.
                    limit = min(parallelism, concurrency() if concurrency else workers)
                    while len(pending) < limit:
                        future = SQL_READERS.submit(context.copy().run, produce)
                        pending.add(future)
                        future.add_done_callback(completed)
            if not pending:
                finished.set()
        ready.set()

    with state_lock:
        pending.add(SQL_READERS.submit(context.copy().run, produce))
        for future in tuple(pending):
            future.add_done_callback(completed)

    def read():
        with state_lock:
            if errors:
                raise errors[0]
            if cancelled():
                return None
        batch = []
        while len(batch) < PAGE_SIZE:
            try:
                batch.append(pages.get_nowait())
            except Empty:
                break
        if batch:
            return batch
        if finished.is_set():
            # Completion can race the empty read above. Check once more after
            # joining the producer so its last row is never mistaken for EOF.
            if errors:
                raise errors[0]
            try:
                return [pages.get_nowait()]
            except Empty:
                return None
        return ()

    try:
        yield read
    finally:
        stopped.set()
        with state_lock:
            futures, active = tuple(pending), tuple(drivers.values())
        for future in futures:
            future.cancel()
        # psycopg supports cancelling a running query from another thread.
        # SQLite uses the progress handler above on its owning connection.
        for driver, error_type in active:
            if cancel := getattr(driver, "cancel", None):
                try:
                    cancel()
                except error_type:
                    # The producer can finish/close between this check and
                    # cancel(); a disconnected consumer has no more work.
                    pass


def indexed_predicate(model, predicate):
    """Recognize direct B-tree probes in a compiled Django Q, regardless of operator name."""
    for part in predicate.children:
        if isinstance(part, _CandidateRowPredicate):
            part = part.source_expressions[0]
        if isinstance(part, Q):
            if not indexed_predicate(model, part):
                return False
        elif isinstance(part, tuple) and isinstance(part[0], str):
            field_name, _, lookup = part[0].partition("__")
            if lookup not in ("", "exact", "in", "gt", "gte", "lt", "lte", "range"):
                return False
            try:
                field = model._meta.pk if field_name == "pk" else model._meta.get_field(field_name)
            except FieldDoesNotExist:
                return False
            # Generated domains and compound indexes are declared on Meta.
            # An unconditional leading column supports the same B-tree seek.
            if not (
                field.primary_key
                or field.unique
                or field.db_index
                or any(i.fields and not i.condition and i.fields[0].lstrip("-") == field.name for i in model._meta.indexes)
            ):
                return False
        else:
            return False
    return bool(predicate.children)


def positive_terms(node, negated=False):
    if isinstance(node, bool):
        return
    if isinstance(node, Term):
        if not negated:
            yield node
        return
    for child in node.args:
        yield from positive_terms(child, negated != (node.op == "not"))


def sql_snapshot_search(scope, query, *, public=False, ranked=False, settled=False):
    """Return a lazy metadata queryset, or defer external work and syntax errors to the stream."""
    try:
        return SnapshotSearch(scope, query, public=public).sql_queryset(ranked=ranked, settled=settled)
    except (ValueError, ValidationError):
        return None


class SnapshotSearch:
    def __init__(
        self,
        scope,
        query,
        *,
        config=None,
        stop_event=None,
        rules=None,
        stack=(),
        public=False,
        streaming=False,
        allow_search_fallback=False,
        progress=None,
    ):
        self.progress = progress
        self.scope = scope
        self.tree = parse(query)
        self.terms = tuple(dict.fromkeys(leaves(self.tree)))
        self.operator_terms = {
            t: plugin_operators()[t.field][0] for t in self.terms if t.field not in BUILTIN_TERMS and "__" not in t.field
        }
        if self.operator_terms:
            if public:
                raise ValueError("Plugin search operators are available only in administrative searches")
            if any(t in self.operator_terms for t in positive_terms(self.tree, negated=True)):
                raise ValueError("Plugin search operators cannot be negated")
        if rules is None and any(t.field == "folder" or "__" in t.field for t in self.terms):
            from archivebox.core.smart_folders import RuleQuery

            rules = RuleQuery(scope=scope)
        counts = {t for t in self.terms if t.field.startswith("url_count__")}
        self.sql = {
            t: q
            for t in self.terms
            if t not in counts and (q := sql_leaf(t, scope.db, rules=rules, stack=stack, public=public)) is not None
        }
        if counts:
            from archivebox.search.advanced import URL_COUNT_LOOKUPS

            # Count the entire visible SQL result, never a page or an incomplete
            # full-text stream. OR between a row and its aggregate has no single
            # input set. Keep alternatives together before AND url_count__gt:1.
            def grouped(node):
                if isinstance(node, Term):
                    return False
                if node.op == "and":
                    return any(grouped(child) for child in node.args)
                return bool(counts.intersection(leaves(node))) and (node.op != "not" or isinstance(node.args[0], Expr))

            if grouped(self.tree):
                raise ValueError("Combine url_count with other filters using AND.")
            if len(self.sql) + len(counts) != len(self.terms):
                raise ValueError("Use database search fields with url_count.")
            predicate = sql_bounds(self.tree, self.sql, db=scope.db)[1]
            rows = scope if predicate is True else scope.filter(predicate)
            # A grouped subquery keeps later PK probes outside the count.
            # A joined filter can match the same snapshot through multiple tags.
            urls = rows.order_by().values("url").annotate(url_count=Count("pk", distinct=True))
            for term in counts:
                if term.field.removeprefix("url_count__") not in URL_COUNT_LOOKUPS or not term.value.isdecimal():
                    raise ValueError("Compare url_count with a nonnegative integer.")
                self.sql[term] = Q(url__in=urls.filter(**{term.field: int(term.value)}).values("url"))
            if rules is not None:
                rules.uses_url_count = True
        self.evidence = {
            t: text_metadata(t, public=public) | recorded_path_contains(t.value) for t in self.terms if t.field in {"word", "literal"}
        }
        self.url_hints = {}
        self.indexed_evidence = {}
        for term in self.terms:
            predicate = self.sql.get(term)
            if predicate and not predicate.negated and len(predicate.children) == 1:
                proof = predicate.children[0]
                if isinstance(proof, _CandidateRowPredicate) and proof.candidates is not None:
                    # Verify an indexed prefix before building the full posting set.
                    # Scope and the point predicate still have to prove each hit.
                    self.indexed_evidence[term] = Q(pk__in=proof.candidates[:PAGE_SIZE]) & proof.source_expressions[1]
                    continue
            if term.field == "tags":
                # An exact spelling is sufficient evidence for its substring.
                # Keep the complete predicate for other spellings and overlaps.
                self.indexed_evidence[term] = tags_predicate(term, exact=True)
                continue
            if term.field in {"meta", "title", "owner"}:
                self.indexed_evidence[term] = self.metadata_hints(term, public=public)
                continue
            if term.field not in {"url", "word", "literal", "linkedfrom", "linksto"}:
                continue
            hint = url_substring_hint(term.value, scope.db)
            if hint is not None:
                self.url_hints[term] = hint
            if term.field in {"url", "word", "literal"}:
                if hint is not None:
                    self.indexed_evidence[term] = hint & substring("url", term.value)
                continue
            endpoints = self.link_endpoints(term)
            if hint is not None:
                indexed_endpoints = self.link_endpoints(term, scope=self.index_probe_scope).filter(hint)
                # SQLite materializes the RHS of IN before yielding one child.
                # Start with a page of matching endpoints; the complete
                # predicate below still covers every source and every file.
                if term.field == "linkedfrom":
                    children = self.index_probe_scope.filter(parent_snapshot_id=OuterRef("pk"))
                    indexed_endpoints = indexed_endpoints.filter(Exists(children))
                    self.indexed_evidence[term] = Q(parent_snapshot_id__in=indexed_endpoints.values("pk")[:PAGE_SIZE])
                else:
                    # Limit distinct sources, so hundreds of children sharing
                    # a parent do not crowd other matching sources off page one.
                    parents = indexed_endpoints.exclude(parent_snapshot_id=None).values("parent_snapshot_id").distinct()
                    self.indexed_evidence[term] = Q(pk__in=parents[:PAGE_SIZE])
            # Only actual parents/children can provide database link evidence.
            # Keep the broader substring pass for paths, lookalikes and ports.
            if term.field == "linkedfrom":
                children = scope.order_by().filter(parent_snapshot_id__isnull=False)
                endpoints = endpoints.filter(pk__in=children.values("parent_snapshot_id").distinct())
            self.evidence[term] = self.recorded_links(term, endpoints)
        self.config = config
        self.streaming = streaming
        self.stop_event = stop_event
        self.partial = False
        self.usage = Counter()
        # Replace the pair together so the HTTP stream always samples one batch.
        self.archive_batch = (0, 0)
        self.link_cache = {}
        self.reverse = {}
        self.legacy_hits = {}
        self.word_hits = defaultdict(set)
        self.exhausted_words = set()
        self.hinted_ids = {}
        self.scan_deadline = None
        self.allow_search_fallback = allow_search_fallback and streaming and not public
        self.backend_handshake = None
        self.backend_started = None
        self.fallback_candidates = SEARCH_FALLBACK_CANDIDATES
        self.deadline = math.inf
        # Validate all supplied operators before eliminating dead branches.
        # Contradictions and tautologies need no provider coverage or scans.
        self.tree = simplify(self.tree, {})
        self.terms = tuple(dict.fromkeys(leaves(self.tree)))
        for predicates in (self.sql, self.evidence, self.indexed_evidence, self.url_hints):
            for term in predicates.keys() - set(self.terms):
                del predicates[term]

    def phase(self, name, provider="", **timing):
        return self.progress.phase(name, provider, **timing) if self.progress else nullcontext()

    def sql_rows(self, rows, *, activity="sql"):
        # On SQLite most of a sparse scan runs in fetchmany(), after execute()
        # returns. Attribute the wait for each next row, including the last one.
        return self.progress.reading(rows, activity) if self.progress else rows

    @cached_property
    def env(self):
        self.config = self.config or get_config()
        return plugin_command_env(config=self.config)

    @cached_property
    def backend(self):
        self.config = self.config or get_config()
        return get_backend(config=self.config)

    @cached_property
    def search_fallback(self):
        if not self.allow_search_fallback or self.backend is None or not self.backend.config.search_fallback:
            return None
        config = self.config or get_config()
        selected = normalize_search_backend_name(config.get("SEARCH_BACKEND_ENGINE"))
        providers = get_search_backends()
        if providers.get(selected) != self.backend:
            return None
        return next((p for p in providers.values() if p.config.search_scan and config.get(p.enabled_key, True)), None)

    def observe_backend(self, connected):
        if self.backend_handshake is not None or self.backend_started is None:
            return
        if connected:
            self.backend_handshake = True
        elif self.search_fallback and all(
            shutil.which(self.env.get(binary.name.strip("{}"), binary.name), path=self.env.get("PATH"))
            for binary in self.search_fallback.config.required_binaries
        ):
            # Do not enter the scanner's dependency resolver for a missing binary.
            self.backend_handshake = False
            self.scan_deadline = self.backend_started + SCAN_SECONDS

    def active(self):
        if self.stop_event and self.stop_event.is_set():
            return False
        if not self.streaming and time.monotonic() >= self.deadline:
            self.partial = True
            return False
        return True

    def queryset(self):
        queryset = self.sql_queryset()
        if queryset is not None:
            return queryset
        # Forms, exports and REST pagination require a queryset; the SSE path
        # consumes stream() directly and publishes before expensive reads finish.
        from archivebox.search.query import filter_search_ids

        ids = list(self.stream())
        qs = filter_search_ids(self.scope, ids)
        if not self.scope.query.order_by and ids:
            # Keep SQL size bounded even for broad metadata branches.
            head = ids[:500]
            qs = qs.order_by(Case(*(When(pk=pk, then=Value(i)) for i, pk in enumerate(head)), default=Value(len(head))), "pk")
        qs.search_partial = self.partial
        return qs

    @cached_property
    def index_probe_scope(self):
        # On SQLite a low-selectivity permissions equality can displace BOTH
        # the hostname and parent indexes. Seek in the indexed field first,
        # checking the original scope by PK for each candidate (including
        # both ends of a relationship). PostgreSQL can plan the join itself.
        if self.scope.query.where and connections[self.scope.db].vendor == "sqlite":
            permitted = self.scope.filter(pk=OuterRef("pk"))
            return self.scope.model._base_manager.using(self.scope.db).filter(Exists(permitted))
        return self.scope

    def metadata_hints(self, term, *, public):
        # These are sufficient matches for the existing meta predicate, never
        # restrictions on it. Substrings, other casing and JSON still follow.
        # In particular a domain key alone cannot prove a literal URL match.
        value = term.value
        hints = Q()
        url_hint = url_substring_hint(value, self.scope.db) if term.field == "meta" else None
        if url_hint is not None:
            if "://" not in value:
                # Separate schemes preserve URL-index order with LIMIT. An
                # OR over both can require sorting every matching URL.
                for scheme in ("https://", "http://"):
                    scheme_hint = url_substring_hint(scheme + value, self.scope.db)
                    if scheme_hint is not None:
                        hints |= scheme_hint & substring("url", value)
            if "://" in value or "." in value:
                hints |= url_hint & substring("url", value)
        # SQLite's BINARY indexes cannot seek a case-insensitive LIKE. Probe
        # literal prefixes including the common capitalized title spelling.
        spellings = (value, value.capitalize()) if value.isascii() and value.islower() else (value,)
        if term.field in {"meta", "title"}:
            for prefix in dict.fromkeys(spellings):
                if prefix.isascii() and connections[self.scope.db].vendor == "sqlite":
                    hints |= Q(title__gte=prefix, title__lt=url_prefix_upper_bound(prefix))
                else:
                    hints |= Q(title__startswith=prefix) & substring("title", value)

        if term.field == "meta":
            # A comma in meta is literal, unlike a comma-separated tags operator.
            tags = tag_assignments_matching(Q(name__in=spellings))
            hints |= Q(pk__in=tags.values("snapshot_id"))
        if term.field == "owner" or (term.field == "meta" and not public):
            hints |= owner_predicate(Q(username__in=spellings))
        if term.field == "meta" and value.isascii() and value.isalnum():
            domains = self.scope.model.objects.using(self.scope.db).filter(reversed_domain__icontains=value)
            hints |= Q(reversed_domain__in=domains.order_by().values("reversed_domain").distinct()) & substring("url", value)
        return hints

    @cached_property
    def indexed_bounds(self):
        direct = {term: q for term, q in self.sql.items() if term not in self.indexed_evidence and indexed_predicate(self.scope.model, q)}
        quick, narrow = sql_bounds(self.tree, direct, self.indexed_evidence)
        if self.indexed_evidence and (quick is False or getattr(self.tree, "op", None) == "and"):
            # A hit on any indexed operand can seed an AND. Requiring a
            # prefix hit on every term loses early matches where a sibling
            # only matches as a substring. Check the whole expression instead.
            certain, _ = sql_bounds(self.tree, self.sql, self.evidence)
            hints = [self.indexed_evidence[t] for t in positive_terms(self.tree) if t in self.indexed_evidence]
            if hints and isinstance(certain, Q):
                # A combined OR can discard all the individual indexes.
                # Bound each seek before checking the remaining expression.
                candidates = [
                    Q(pk__in=self.witnesses(wave, indexed=True)[:PAGE_SIZE]) for wave in self.indexed_waves(Q(*hints, _connector=Q.OR))
                ]
                quick = Q(*candidates, _connector=Q.OR) & certain
        return quick, narrow

    @cached_property
    def complete_sql_predicate(self):
        complete = sql_bounds(self.tree, self.sql, db=self.scope.db)[1]
        if sql_predicate_cost(complete)[0]:
            _, possible = sql_bounds(self.tree, self.sql, db=self.scope.db, max_cost=(0, math.inf, math.inf))
            if isinstance(complete, Q) and isinstance(possible, Q) and possible != complete:
                # A cheap upper bound rejects impossible rows before any JSON
                # work, including beneath NOT where no cheap positive exists.
                # sql_bounds already sorts conjuncts by cost. Don't repeat
                # required checks (including correlated subqueries) ahead of
                # themselves. Keep OR and NOT groups intact as single checks.
                if not complete.negated and complete.connector == Q.AND:
                    checks = possible.children if not possible.negated and possible.connector == Q.AND else [possible]
                    possible = Q(*(check for check in checks if check not in complete.children))
                return possible & complete
        return complete

    @property
    def sql_ordering(self):
        # A URL range can start yielding immediately in index order. The
        # primary key breaks ties between captures of the same URL.
        return ("url", "pk") if isinstance(self.tree, Term) and self.tree.field == "meta" else ("pk",)

    @cached_property
    def sql_priorities(self):
        # Both the streamed prefix and later SQL pages must agree on the
        # first sufficient proof for each row, including Boolean queries.
        quick = self.indexed_bounds[0]
        priorities = []
        if isinstance(quick, Q) and quick and quick != self.complete_sql_predicate:
            priorities.extend((self.index_probe_scope, wave) for wave in self.indexed_waves(quick))
        if isinstance(self.tree, Term) and self.tree.field == "meta":
            scalar, _ = sql_bounds(self.tree, self.sql, max_cost=(0, math.inf, math.inf))
            if isinstance(scalar, Q) and scalar and scalar != self.complete_sql_predicate:
                priorities.append((self.scope, scalar))
        return priorities

    def sql_queryset(self, *, ranked=False, settled=False):
        if isinstance(self.tree, bool):
            return self.scope if self.tree else self.scope.none()
        if len(self.sql) != len(self.terms):
            return None
        standalone_meta = isinstance(self.tree, Term) and self.tree.field == "meta"
        if ranked and (
            standalone_meta or (any(t.field in {"meta", "url"} for t in self.indexed_evidence) and isinstance(self.indexed_bounds[0], Q))
        ):
            # Let the stream paint the first ranked page. Subsequent pages
            # use the same priority predicates in SQL, never the UUIDs of
            # every matching row. Explicit sorts need no relevance expression.
            if not settled:
                return None
            matches = self.scope.filter(self.complete_sql_predicate)
            if self.sql_priorities:
                waves = [When(q, then=Value(i)) for i, (_, q) in enumerate(self.sql_priorities)]
                return matches.alias(search_rank=Case(*waves, default=Value(len(waves)))).order_by("search_rank", *self.sql_ordering)
            return matches.order_by(*self.sql_ordering)
        return self.scope.filter(self.complete_sql_predicate)

    def disk_budget_available(self):
        return self.streaming or all(self.usage[name] < maximum for name, maximum in DISK_LIMITS.items())

    def scan_seconds_left(self):
        # Start the single scan budget at first use, after cheap indexed/SQL
        # matches. Every branch, candidate page and semaphore wait shares it.
        now = time.monotonic()
        if self.scan_deadline is None:
            self.scan_deadline = now + SCAN_SECONDS
            if not self.streaming:
                self.scan_deadline = min(self.deadline, self.scan_deadline)
        return max(0, self.scan_deadline - now)

    def scan_available(self):
        return self.scan_seconds_left() > 0 and all(self.usage[key] < limit for key, limit in DISK_LIMITS.items())

    def command_records(self, command, payload, *, env=None, scan=False, activity="provider", deadline_bound=False):
        from abx_dl.execution import iter_plugin_command

        if not self.streaming and not scan and not deadline_bound:
            lines = iter_plugin_command(
                command,
                stdin=[json.dumps(payload)],
                cwd=CONSTANTS.DATA_DIR,
                env=env,
                stop_event=self.stop_event,
                timeout=max(0.01, self.deadline - time.monotonic()),
            )
            try:
                for line in lines:
                    yield json.loads(line)
            finally:
                lines.close()
            return

        def time_left():
            if scan:
                return self.scan_seconds_left()
            return max(0, self.deadline - time.monotonic()) if deadline_bound else None

        with self.phase("queue", timeout=time_left()):
            while not EXTERNAL_SLOTS.acquire(timeout=min(0.1, self.scan_seconds_left()) if scan else 0.1):
                if not self.active() or time_left() == 0 or (scan and not self.scan_available()):
                    return
        last_activity = time.monotonic()
        cancellation = self.stop_event

        class ScanCancellation(Event):
            def is_set(self):
                if cancellation and cancellation.is_set():
                    return True
                if time.monotonic() - last_activity > STALL_SECONDS:
                    raise TimeoutError("The search provider stopped responding")
                return False

        try:
            if time_left() == 0 or (scan and not self.scan_available()):
                return
            lines = iter_plugin_command(
                command,
                stdin=[json.dumps(payload)],
                cwd=CONSTANTS.DATA_DIR,
                env=env,
                stop_event=ScanCancellation(),
                timeout=time_left(),
            )
            if self.progress:
                lines = self.progress.reading(
                    lines,
                    activity,
                    command.plugin_name if activity == "provider" else "",
                    timeout=time_left(),
                    idle_since=lambda: (last_activity, STALL_SECONDS),
                )
            try:
                for line in lines:
                    last_activity = time.monotonic()
                    try:
                        record = json.loads(line)
                    except ValueError:
                        if deadline_bound:
                            continue
                        raise
                    if isinstance(record, dict) and record.get("progress") is True:
                        continue
                    yield record
            finally:
                lines.close()
        except subprocess.TimeoutExpired:
            if not scan:
                raise
            self.partial = True
        finally:
            EXTERNAL_SLOTS.release()

    @staticmethod
    def outlink_paths(snapshot, root):
        folders = snapshot.storage_path_candidates()
        if any(not folder.is_relative_to(root) or ".." in folder.parts for folder in folders):
            return None
        return [str(folder.relative_to(root)) for folder in folders]

    def link_rows(self, snapshots):
        # Amortize interpreter startup across a DB page. Each completed source
        # can yield results without waiting on later storage reads.
        from abx_dl.models import PluginCommand

        root = CONSTANTS.ARCHIVE_DIR
        reader = Path(__file__).with_name("outlinks.py")
        command = PluginCommand(name="outlinks", plugin_name="archivebox", path=Path(sys.executable), args=["-I", str(reader)])
        for batch in batched(snapshots, PAGE_SIZE):
            if not self.streaming:
                yield from self.preview_link_rows(batch, root, command)
                continue
            paths, pending = [], []
            for snapshot in batch:
                if not self.active():
                    return
                path = self.outlink_paths(snapshot, root)
                if path is None:
                    yield snapshot, set(), False
                    continue
                paths.append(path)
                pending.append(snapshot)
            if not pending:
                continue
            records = self.command_records(command, {"root": str(root), "snapshots": paths}, activity="links")
            try:
                self.archive_batch = (0, len(pending))
                for index, snapshot in enumerate(pending, 1):
                    urls = set()
                    for item in records:
                        if isinstance(item, str):
                            urls.add(item)
                        else:
                            self.archive_batch = (index, len(pending))
                            yield snapshot, urls, item["complete"]
                            break
                    else:
                        if self.active():
                            raise RuntimeError("Outlink reader stopped before completing its batch")
                        return
            finally:
                records.close()

    def preview_link_rows(self, snapshots, root, command):
        paths = {snapshot.pk: self.outlink_paths(snapshot, root) for snapshot in snapshots if snapshot.pk not in self.link_cache}
        valid = [path for path in paths.values() if path is not None]
        records = None
        if valid and self.active() and self.disk_budget_available():
            records = self.command_records(
                command,
                {
                    "root": str(root),
                    "snapshots": valid,
                    "byte_limit": DISK_LIMITS["bytes"] - self.usage["bytes"],
                    "file_limit": DISK_LIMITS["files"] - self.usage["files"],
                },
                activity="links",
            )
        try:
            for snapshot in snapshots:
                if not self.active():
                    return
                if snapshot.pk not in self.link_cache:
                    result = None
                    if records is not None and paths[snapshot.pk] is not None:
                        try:
                            result = next(records, None)
                        except (SubprocessError, ValueError, OSError):
                            pass
                    if result is None:
                        self.link_cache[snapshot.pk] = set(), False
                    else:
                        self.usage.update(result["usage"])
                        self.link_cache[snapshot.pk] = set(result["links"]), result["complete"]
                yield snapshot, *self.link_cache[snapshot.pk]
        finally:
            if records is not None:
                records.close()

    @staticmethod
    def recorded_links(term, endpoints):
        if term.field == "linkedfrom":
            return Q(parent_snapshot_id__in=endpoints.values("pk"))
        # Walk distinct recorded parents through the relationship index. Each
        # candidate needs just one child satisfying the scoped URL predicate.
        parents = (
            endpoints.model.objects.using(endpoints.db).exclude(parent_snapshot_id=None).order_by().values("parent_snapshot_id").distinct()
        )
        return Q(pk__in=parents) & Q(Exists(endpoints.filter(parent_snapshot_id=OuterRef("pk"))))

    def link_endpoints(self, term, *, scope=None):
        scope = self.scope if scope is None else scope
        return scope.order_by().filter(substring("url", term.value), Q(url__istartswith="http://") | Q(url__istartswith="https://"))

    def sources(self, term):
        qs = (
            self.link_endpoints(term)
            .select_related(None)
            .select_related("crawl__created_by")
            .only("pk", "url", "fs_version", "timestamp", "bookmarked_at", "created_at", "crawl__created_by__username")
            .order_by("pk")
        )
        if self.streaming and term in self.url_hints:
            # Captures with no parent edges still have plugin outputs. Read
            # the first indexed source page before searching unrelated URLs.
            first = list(qs.filter(self.url_hints[term]).order_by()[:PAGE_SIZE])
            yield from first
            qs = qs.exclude(pk__in=[snap.pk for snap in first])
        cursor = None
        while self.active():
            page = list(self.sql_rows((qs.filter(pk__gt=cursor) if cursor else qs)[:PAGE_SIZE]))
            if not page:
                return
            yield from page
            cursor = page[-1].pk

    def target_batches(self, term, *, report_sources=False):
        seen, complete = set(), True
        for _, links, done in self.link_rows(self.sources(term)):
            if report_sources and self.progress:
                self.progress.checked += 1
            complete &= done
            new = links - seen
            seen.update(new)
            if new:
                yield new
            if not self.disk_budget_available():
                complete = False
                break
        self.reverse[term] = seen, complete and self.active()

    def provider(self, backend, terms, rows):
        """Yield evidence from registered commands. An omitted answer is unknown."""

        if not backend or not rows or not terms or not self.active():
            return
        command = get_plugin_catalog().command(backend.name, "search_candidates")
        scan = backend.config.search_scan
        if scan and (not command or not self.scan_available()):
            self.partial = True
            return
        if not command:
            # Older third-party indexes still supply positive evidence via
            # their registered search command. A limited posting list cannot prove NOT.
            command = get_plugin_catalog().command(backend.name, "search")
            for term in terms:
                if not command or term.field != "word" or has_uppercase(term.value):
                    continue
                if term not in self.legacy_hits:
                    iterator = iter_backend_content_ids(
                        command,
                        term.value,
                        environ=self.env,
                        timeout=MAX_SECONDS if self.streaming else max(0.01, self.deadline - time.monotonic()),
                        stop_event=self.stop_event,
                    )
                    if self.progress:
                        iterator = self.progress.reading(iterator, "provider", backend.name, timeout=MAX_SECONDS)
                    try:
                        self.legacy_hits[term] = {
                            str(pk).replace("-", ""): 1 / rank
                            for rank, pk in enumerate(iterator if self.streaming else islice(iterator, 500), 1)
                        }
                    finally:
                        iterator.close()
                for pk in rows:
                    if pk in self.legacy_hits[term]:
                        yield pk, {term: True}, {term: self.legacy_hits[term][pk]}
            return
        keys = {str(i): term for i, term in enumerate(terms)}
        candidates = []
        for pk, snap in rows.items():
            candidate = {"id": pk}
            if scan:
                # Derive the path from the DB. The child opens it under the
                # archive root so blocked storage I/O is covered by its timeout.
                candidate["path"] = str(snap.get_storage_path_for_version(snap.fs_version))
            candidates.append(candidate)
        unbounded_stream = self.streaming and not scan
        payload = {
            "streaming": unbounded_stream,
            "terms": [{"key": k, "mode": t.field, "value": t.value} for k, t in keys.items()],
            "candidates": candidates,
            "limits": {
                **{k: v if unbounded_stream else max(0, v - self.usage[k]) for k, v in DISK_LIMITS.items()},
                "seconds": self.scan_seconds_left()
                if scan
                else MAX_SECONDS
                if self.streaming
                else max(0.01, self.deadline - time.monotonic()),
                "per_file": 512 << 10,
            },
        }
        if scan:
            payload["archive_root"] = str(CONSTANTS.ARCHIVE_DIR)
        checked = set()
        self.archive_batch = (0, len(rows))
        iterator = self.command_records(command, payload, env=self.env, scan=scan, activity="files" if scan else "provider")
        try:
            for record in iterator:
                pk = str(record["id"]).replace("-", "")
                if pk not in rows:
                    continue
                checked.add(pk)
                self.archive_batch = (len(checked), len(rows))
                for key in DISK_LIMITS:
                    self.usage[key] += max(0, int(record.get("usage", {}).get(key, 0)))
                matches = {keys[k]: v for k, v in record.get("matches", {}).items() if k in keys and isinstance(v, bool)}
                scores = {
                    keys[k]: v
                    for k, v in record.get("scores", {}).items()
                    if k in keys and isinstance(v, (float, int)) and math.isfinite(v)
                }
                yield pk, matches, scores
        finally:
            iterator.close()

    def scan_content_ids(self, backend):
        """Legacy contents-only search uses the same scoped, bounded candidate command."""
        (term,) = self.terms
        cursor = None
        snapshots = self.scope.select_related("crawl__created_by").order_by("pk")
        while self.active() and self.scan_available():
            page = list((snapshots.filter(pk__gt=cursor) if cursor else snapshots)[:PAGE_SIZE])
            if not page:
                return
            rows = {snap.pk.hex: snap for snap in page}
            for pk, evidence, _ in self.provider(backend, (term,), rows):
                if evidence.get(term):
                    yield pk
            cursor = page[-1].pk
        self.partial = True

    def sqlite_scope_records(self, lookup, scope, term, environment):
        from django.db.backends.sqlite3.base import SQLiteCursorWrapper

        # Compile the authorized queryset here. Providers receive a bound
        # subquery, never SQL supplied by the browser or a collection of IDs.
        try:
            sql, params = scope.query.get_compiler(using=scope.db).as_sql()
        except EmptyResultSet:
            return
        if not self.active():
            return
        with self.phase("queue"):
            while not EXTERNAL_SLOTS.acquire(timeout=0.1):
                if not self.active() or time.monotonic() >= self.deadline:
                    return
        try:
            # Use the backend's functions and collations for nested operators.
            # Close this physical connection instead of returning an attached
            # database or a query-specific score function to the shared pool.
            reader = connections[scope.db].copy()
            with closing(reader.get_new_connection(reader.get_connection_params())) as db:
                db.execute("PRAGMA query_only=ON")
                db.set_progress_handler(lambda: int(not self.active() or time.monotonic() >= self.deadline), 5000)
                with closing(db.cursor(factory=SQLiteCursorWrapper)) as cursor:
                    sql = cursor.convert_query(sql)
                with self.phase("provider", self.operator_terms[term].name):
                    yield from lookup(
                        term.value,
                        connection=db,
                        sql=sql,
                        params=params,
                        environ=environment,
                        timeout=max(0, self.deadline - time.monotonic()),
                        limit=OPERATOR_RESULT_LIMIT,
                    )
        finally:
            EXTERNAL_SLOTS.release()

    def operator_hits(self):
        # Only exact database filters can narrow a ranked provider's input.
        # An unverified or bounded provider result cannot prove NOT or widen
        # an unrelated SQL branch, including in destructive folder rules.
        if len(self.operator_terms) != 1:
            raise ValueError("Use one plugin search operator at a time")
        ((term, backend),) = self.operator_terms.items()
        filters = simplify(self.tree, {term: True})
        if simplify(self.tree, {term: False}) is not False or (
            not isinstance(filters, bool) and any(t not in self.sql for t in leaves(filters))
        ):
            raise ValueError("Combine plugin search operators with database filters using AND")
        self.config = self.config or get_config()
        if not self.config.get(backend.enabled_key, True):
            raise ValueError("This plugin search operator is disabled")
        if filters is False:
            return
        scope = self.scope if filters is True else self.scope.filter(sql_bounds(filters, self.sql)[1])
        self.deadline = time.monotonic() + MAX_SECONDS
        environment = {**self.env, "DATA_DIR": str(CONSTANTS.DATA_DIR)}
        authorized = scope.order_by().values_list("pk", flat=True).distinct()
        db = connections[scope.db]
        lookup = getattr(get_plugin_app(backend.name), "search_scope_sqlite", None)
        candidates = None
        if lookup and db.vendor == "sqlite" and not db.in_atomic_block:
            records = self.sqlite_scope_records(lookup, authorized, term, environment)
        else:
            # A separate connection cannot see uncommitted writes. Keep the
            # command protocol for those transactions and standalone providers.
            command = get_plugin_catalog().command(backend.name, "search_scope")
            if not command:
                raise ValueError("This plugin search operator is unavailable")
            with self.phase("sql"):
                candidates = dict.fromkeys(pk.hex for pk in authorized[: OPERATOR_SCOPE_LIMIT + 1].iterator())
            if len(candidates) > OPERATOR_SCOPE_LIMIT:
                raise ValueError(f"Narrow the search to {OPERATOR_SCOPE_LIMIT} snapshots or fewer to use this operator")
            if not candidates or not self.active():
                return
            request = {"ids": list(candidates), "query": term.value, "limit": OPERATOR_RESULT_LIMIT}
            records = self.command_records(command, request, env=environment, deadline_bound=True)
        from archivebox.search.views import normalize_search_result_id

        results = {}
        try:
            for record in records:
                if not isinstance(record, dict) or not isinstance(record.get("id"), str):
                    continue
                pk = normalize_search_result_id(record["id"])
                if pk is None:
                    continue
                score = record.get("score")
                if (candidates is None or pk in candidates) and (type(score) is int or (type(score) is float and math.isfinite(score))):
                    results[pk] = max(results.get(pk, -math.inf), score)
                    if len(results) == OPERATOR_RESULT_LIMIT:
                        break
        finally:
            records.close()
        # A ranked provider can omit valid snapshots with missing embeddings
        # and may return only its best hits. This is not exhaustive membership.
        self.partial = True
        # Recheck the live collection after provider work: the original
        # permissions and metadata filters can change before results return.
        current_hits = scope.filter(pk__in=results).values_list("pk", flat=True).distinct()
        if self.scope.query.order_by:
            yield from current_hits
        else:
            yield from sorted(current_hits.order_by(), key=lambda pk: (-results[pk.hex], pk))

    def stream(self):
        # Closing a partially consumed stream also releases its prefetched index pages.
        with ExitStack() as stack:
            yield from self._stream(stack)

    def _stream(self, stack):
        if self.operator_terms:
            yield from self.operator_hits()
            return
        qs = self.scope
        with self.phase("planning"):
            matches = self.sql_queryset()
        if matches is not None:
            if not qs.query.order_by:
                # Every SQL operator uses the same proof/cost rules. Indexed
                # sufficient proofs can publish first, and a cheap branch of
                # a mixed operator need not wait for its JSON branch.
                quick, _ = self.indexed_bounds
                head = set()
                if isinstance(quick, Q) and quick != self.complete_sql_predicate:
                    cheap_quick, _ = sql_predicate_bounds(quick, (0, math.inf, math.inf))
                    if isinstance(cheap_quick, Q):
                        for pk in self.sql_rows(self.indexed_witnesses(cheap_quick)):
                            head.add(pk)
                            yield pk
                if head:
                    matches = matches.exclude(pk__in=head)
                remaining = qs.exclude(pk__in=head) if head else qs
                stream_operands = (
                    self.streaming
                    and not connections[qs.db].in_atomic_block
                    and any(sql_predicate_cost(part)[0] for part in self.sql.values())
                )
                # A standalone meta search already ranks scalar hits before
                # inherited or per-snapshot JSON hits. Keep that first page
                # priority when the remaining JSON work uses parallel readers.
                standalone_meta = isinstance(self.tree, Term) and self.tree.field == "meta"
                if (not stream_operands or standalone_meta) and sql_predicate_cost(self.complete_sql_predicate)[0]:
                    cheap, _ = sql_bounds(self.tree, self.sql, max_cost=(0, math.inf, math.inf))
                    if isinstance(cheap, Q):
                        rows = remaining.filter(cheap).order_by().values_list("pk", flat=True)
                        for pk in self.sql_rows(rows.iterator(chunk_size=1)):
                            if not self.active():
                                return
                            yield pk
                        matches = matches.exclude(cheap)
                        remaining = remaining.exclude(cheap)
                if stream_operands:
                    # Necessary cheap restrictions apply to every source.
                    # Each remaining operator owns its reader; nested OR
                    # and AND share the same bounded scheduling and proofs.
                    _, possible = sql_bounds(self.tree, self.sql, db=qs.db, max_cost=(0, 0, math.inf))
                    if isinstance(possible, Q):
                        remaining = remaining.filter(possible)
                    yield from self.stream_sql(remaining, stack)
                    return
            # On a sparse predicate, fetching a batch delays its first match
            # until SQLite finds the last one (or exhausts the collection).
            if not self.active():
                return
            for pk in self.sql_rows(matches.values_list("pk", flat=True).iterator(chunk_size=1 if self.streaming else PAGE_SIZE)):
                if not self.active():
                    return
                yield pk
            return
        self.deadline = time.monotonic() + MAX_SECONDS
        with self.phase("planning"):
            certain, possible = sql_bounds(self.tree, self.sql, self.evidence)
        if possible is False:
            return
        if isinstance(possible, Q):
            qs = qs.filter(possible)
        ordered = bool(qs.query.order_by)
        predicates = self.sql | self.evidence
        flags = {f"_abx_filter_{i}": term for i, term in enumerate(predicates)}
        qs = qs.annotate(**{name: Case(When(predicates[t], then=Value(True)), default=Value(False)) for name, t in flags.items()})
        # REST and exports preselect relations for serialization. Candidate
        # pages need their own narrower projection until membership is known.
        qs = (
            qs.select_related(None)
            .select_related("crawl__created_by")
            .only(
                "pk",
                "title",
                "url",
                "fs_version",
                "timestamp",
                "created_at",
                "bookmarked_at",
                "crawl__created_by__username",
            )
        )
        confirmed = set()
        if not ordered:
            # Postings are a small, ranked starting set. A selective term can
            # have dozens of indexed hits while evaluating a broad SQL operand
            # against every snapshot (e.g. traversing JSON) is slow.
            # Check the original expression and scope, then continue the normal
            # plan for everything the index did not confirm.
            # Provider IDs use compact strings. Share the same set with both
            # index readers so metadata/index overlap does not repeat SQL,
            # JSON checks or candidate subprocesses for an emitted row.
            words = tuple(dict.fromkeys(t for t in positive_terms(self.tree) if t.field == "word" and not has_uppercase(t.value)))
            quick, narrow = self.indexed_bounds
            if not isinstance(quick, Q) and isinstance(narrow, Q) and isinstance(certain, Q):
                # An indexed restriction can be necessary without being
                # sufficient (e.g. domain AND text). Check metadata for one
                # page of that small candidate stream before probing the index.
                quick = certain & Q(pk__in=self.witnesses(narrow)[:PAGE_SIZE])
            text = tuple(dict.fromkeys(t for t in positive_terms(self.tree) if t.field in {"word", "literal"}))
            # Prefetch the index while checking one bounded metadata page.
            # Global metadata ranking must not hold ready index matches behind
            # a catalog scan; explicit column ordering takes the ordered path.
            sql_ready = threading.Event()
            sql_started = time.monotonic()
            postings = self.indexed_hits(stack, qs, flags, words, confirmed, sql_ready)
            sql_readers = []
            metadata_certain = metadata_possible = None
            candidate_scope = self.scope
            if text and isinstance(certain, Q):
                # Any JSON traversal can hold cheap SQL or ready index matches
                # behind a full scan. Cost bounds keep the affordable proofs
                # of each operator, including inside OR and NOT, and leave
                # expensive unknowns for candidate checks or independent scans.
                metadata_certain, metadata_possible = sql_bounds(
                    self.tree,
                    self.sql,
                    self.indexed_evidence | self.evidence,
                    max_cost=(0, math.inf, math.inf),
                )
                necessary = self.complete_sql_predicate
                if isinstance(necessary, Q) and sql_predicate_cost(necessary)[0]:
                    # Offer required membership as an input restriction. The
                    # reader can prepare a small shared set once, but must not
                    # repeat a broad JSON query merely to discover each range.
                    witnesses = self.witnesses(necessary)
                    candidate_scope = candidate_scope.filter(
                        _CandidateRowPredicate(
                            Q(pk__in=witnesses),
                            Q(Exists(witnesses.filter(pk=OuterRef("pk")))),
                        ),
                    )
                if isinstance(metadata_certain, Q):
                    head = self.scope.order_by().values("pk")[:PAGE_SIZE]
                    candidates = self.scope.filter(pk__in=head).order_by()
                    candidates.query._candidate_row = True
                    for pk in self.ranked_metadata(text, metadata_certain, candidates):
                        confirmed.add(pk.hex)
                        yield pk
                # A separate connection cannot see an enclosing transaction's
                # uncommitted rows. Otherwise SQL scans and index reads are
                # independent producers, with the same scope and proof bounds.
                if self.streaming and not connections[self.scope.db].in_atomic_block:
                    remaining = self.scope.order_by()
                    if isinstance(metadata_possible, Q):
                        remaining = remaining.filter(metadata_possible)
                        candidate_scope = candidate_scope.filter(metadata_possible)
                    # Input discovery needs only necessary restrictions. The
                    # exact row query below rejects already-proved metadata;
                    # repeating that rejection while locating windows doubles
                    # every metadata comparison across a sparse collection.
                    window_scope = candidate_scope
                    if isinstance(metadata_certain, Q):
                        # A sufficient cheap proof already satisfies the whole
                        # expression. Requiring the expensive upper bound again
                        # would serialize ready matches behind redundant JSON.
                        rows = self.scope.filter(metadata_certain).order_by().values_list("pk", flat=True)
                        activity = "json" if sql_predicate_cost(rows.query)[0] else "sql"
                        sql_readers.append((stack.enter_context(prefetch_sql(rows, self.stop_event, sql_ready)), activity))
                        remaining = remaining.exclude(metadata_certain)
                    rows = remaining.filter(certain).values_list("pk", flat=True)
                    activity = "json" if sql_predicate_cost(rows.query)[0] else "sql"
                    # Page a cheap input scope while retaining every original
                    # restriction in rows. Repeating an expensive semijoin to
                    # locate each input window would multiply its full scan.
                    sql_readers.append((stack.enter_context(prefetch_sql(rows, self.stop_event, sql_ready, scope=window_scope)), activity))
            elif isinstance(quick, Q):
                for pk in self.sql_rows(self.indexed_witnesses(quick)):
                    confirmed.add(pk.hex)
                    yield pk
            for pk in postings:
                progressed = pk is not None
                if pk is not None and pk.hex not in confirmed:
                    confirmed.add(pk.hex)
                    yield pk
                # Empty index pages are scheduling opportunities too. Ready
                # SQL proofs must not wait for a provider's entire posting set.
                for reader, activity in tuple(sql_readers):
                    page = reader()
                    if page is None:
                        sql_readers.remove((reader, activity))
                        progressed = True
                        continue
                    progressed |= bool(page)
                    for pk in page:
                        if pk.hex not in confirmed:
                            confirmed.add(pk.hex)
                            yield pk
                if not progressed and self.active():
                    with self.phase("provider", self.backend.name, started=sql_started):
                        sql_ready.wait(0.1)
                sql_ready.clear()
            # Native postings establish cheap facts first. Only candidates
            # still unresolved after combining those facts need full SQL/JSON
            # verification, before the exhaustive catalog passes below.
            if self.hinted_ids:
                remaining = (pk for pk in self.hinted_ids if pk.hex not in confirmed)
                for batch in batched(remaining, PAGE_SIZE):
                    if words and set(words) == self.exhausted_words:
                        # Reuse accumulated facts to check only unresolved SQL
                        # proofs. Annotating the original tree would rescan JSON
                        # for operands already established by native postings.
                        hits = self.confirm_postings([pk.hex for pk in batch])
                    else:
                        candidates = qs.filter(pk__in=batch).order_by()
                        candidates.query._candidate_row = True
                        rows = {snap.pk: snap for snap in self.sql_rows(candidates)}
                        hits = self.page([rows[pk] for pk in batch if pk in rows], flags)
                    for pk in hits:
                        if pk.hex not in confirmed:
                            confirmed.add(pk.hex)
                            yield pk
            if text and isinstance(certain, Q):
                parallel_sql = self.streaming and not connections[self.scope.db].in_atomic_block
                while sql_readers and self.active():
                    sql_ready.clear()
                    progressed = False
                    for reader, activity in tuple(sql_readers):
                        page = reader()
                        if page is None:
                            sql_readers.remove((reader, activity))
                            progressed = True
                            continue
                        progressed |= bool(page)
                        for pk in page:
                            if pk.hex not in confirmed:
                                confirmed.add(pk.hex)
                                yield pk
                    if sql_readers and not progressed:
                        with self.phase(sql_readers[0][1], started=sql_started):
                            sql_ready.wait(0.1)
                if not parallel_sql and isinstance(metadata_certain, Q):
                    for pk in self.ranked_metadata(text, metadata_certain, self.scope):
                        if pk.hex not in confirmed:
                            confirmed.add(pk.hex)
                            yield pk
                # Complete deferred SQL proofs as well as cheap proofs. Index
                # candidates also check expensive predicates when required by
                # an AND, so changing discovery order does not lose matches.
                if not parallel_sql:
                    remaining = candidate_scope.order_by()
                    if isinstance(metadata_possible, Q):
                        remaining = remaining.filter(metadata_possible)
                    if isinstance(metadata_certain, Q):
                        remaining = remaining.exclude(metadata_certain)
                    rows = remaining.filter(certain).values_list("pk", flat=True)
                    activity = "json" if sql_predicate_cost(rows.query)[0] else "sql"
                    for pk in self.sql_rows(rows.iterator(chunk_size=1), activity=activity):
                        if not self.active():
                            return
                        if pk.hex not in confirmed:
                            confirmed.add(pk.hex)
                            yield pk
                qs = qs.exclude(certain)
            reverse_lookup = isinstance(self.tree, Term) and self.tree.field == "linkedfrom"
            if isinstance(certain, Q) and not text:
                # Each SQL witness is sufficient on its own. Do not repeat
                # expensive "possible" predicates, such as inspecting JSON keys.
                for pk in self.sql_rows(self.witnesses(certain).iterator(chunk_size=1)):
                    if not self.active():
                        return
                    if pk.hex not in confirmed:
                        if reverse_lookup:
                            confirmed.add(pk.hex)
                        yield pk
                if reverse_lookup:
                    # Parsed destinations are exact saved URLs. Probe the URL
                    # index within scope without rerunning the source search for
                    # every file batch. target_batches already deduplicates URLs.
                    for targets in self.target_batches(self.tree, report_sources=True):
                        for batch in batched(targets, 256):
                            for pk in self.sql_rows(self.scope.filter(url__in=batch).order_by().values_list("pk", flat=True)):
                                if pk.hex not in confirmed:
                                    yield pk
                    self.partial |= not self.reverse[self.tree][1]
                    return
                qs = qs.exclude(certain)
            if words and set(words) == self.exhausted_words:
                # All SQL proofs were streamed above. In a positive expression
                # every further match must have a posting for at least one word.
                # The last contributing posting checks the full expression. A
                # negative or unenumerated operand still needs candidate checks.
                # Exhaustion does not certify that every snapshot was indexed.
                self.partial = True
                return
        if ordered:
            if not qs.totally_ordered:
                qs = qs.order_by(*qs.query.order_by, "pk")
        else:
            qs = qs.order_by("pk")
        offset, cursor = 0, None
        while self.active():
            # Close the DB cursor before spawning a plugin or reading archive
            # storage. Keyset pagination is cheap when rank has no explicit sort.
            if ordered:
                page = list(self.sql_rows(qs[offset : offset + PAGE_SIZE]))
            else:
                page = list(self.sql_rows((qs.filter(pk__gt=cursor) if cursor else qs)[:PAGE_SIZE]))
            if not page:
                break
            # Unordered SQL proofs have already streamed. If file verification
            # is all that remains, stop paging the DB once its budget is spent.
            if (
                not ordered
                and self.scan_deadline is not None
                and (not self.scan_available() or (self.backend_handshake is False and not self.fallback_candidates))
                and not any(term.field in {"linksto", "linkedfrom"} for term in self.terms)
            ):
                self.partial = True
                break
            # A short final DB page gives an exact denominator for free. Never
            # issue a COUNT or walk a second cursor just to animate the toolbar.
            if self.progress and len(page) < PAGE_SIZE:
                self.progress.total = offset + len(page)
            # Both sets are already in memory. A NOT IN of every previous
            # hit would rebind the entire stream for each fallback page.
            # Advance the cursor on the original page even if all rows were
            # checked above, so later file-only matches remain reachable.
            candidates = page if ordered else [snap for snap in page if snap.pk not in self.hinted_ids and snap.pk.hex not in confirmed]
            hits = self.page(candidates, flags, offset=offset)
            if ordered:
                matched = set(hits)
                yield from (snap.pk for snap in page if snap.pk in matched)
            else:
                yield from hits
            if self.progress:
                self.progress.checked = offset + len(page)
            if len(page) < PAGE_SIZE:
                break
            if self.streaming:
                self.link_cache.clear()
            cursor = page[-1].pk
            offset += PAGE_SIZE

    def stream_sql(self, scope, stack):
        """Compose exact SQL membership as independent Boolean operands arrive."""
        ready = threading.Event()
        started = time.monotonic()
        readers_stack = stack.enter_context(ExitStack())
        predicates = {}

        def collect(node):
            predicate = sql_bounds(node, self.sql, db=scope.db)[1]
            # Keep cheap SQL groups together. Expensive groups expose their
            # operands without distributing AND over OR or duplicating work.
            fields = {term.field for term in leaves(node)}
            if getattr(node, "op", None) in {"and", "or"} and len(fields) > 1 and sql_predicate_cost(predicate)[:2] > (0, 0):
                # The same operator can share its relation scans and SQL
                # short-circuiting across values. Splitting every value into a
                # reader repeats those scans, especially for negated groups.
                groups, children = defaultdict(list), []
                for child in node.args:
                    fields = {term.field for term in leaves(child)}
                    if len(fields) == 1:
                        groups[next(iter(fields))].append(child)
                    else:
                        children.append(collect(child))
                for parts in groups.values():
                    children.append(collect(parts[0] if len(parts) == 1 else Expr(node.op, tuple(parts))))
                return Expr(node.op, tuple(children))
            predicates[node] = predicate
            return node

        tree = collect(self.tree)
        costs = {node: sql_predicate_cost(predicate) for node, predicate in predicates.items()}
        seen = {node: set() for node in predicates}
        complete = set()

        def bounds(node, candidates=None):
            if node in predicates:
                if candidates is None:
                    # None means the unfinished source can still match any ID.
                    return seen[node] if node in complete else None
                return candidates & seen[node]
            parts = [bounds(child, candidates) for child in node.args]
            if node.op == "or":
                return None if any(part is None for part in parts) else set.union(*parts)
            known = [part for part in parts if part is not None]
            return set.intersection(*known) if known else None

        def residual(node, pk):
            if node in predicates:
                if pk in seen[node]:
                    return True
                return False if node in complete else predicates[node]
            decisive = node.op == "or"
            parts = [residual(child, pk) for child in node.args]
            if any(part is decisive for part in parts):
                return decisive
            unknown = [part for part in parts if not isinstance(part, bool)]
            return Q(*unknown, _connector=Q.OR if decisive else Q.AND) if unknown else not decisive

        readers = {}

        def concurrency():
            # Independent operands already overlap their work. Let a selective
            # one finish and narrow the Boolean expression before giving broad
            # scans extra readers; the last operand can then use the free slots.
            return 1 if len(readers) > 1 else SQL_READERS._max_workers

        for node in sorted(predicates, key=costs.__getitem__):
            rows = scope.filter(predicates[node]).order_by().values_list("pk", flat=True)
            # Costly predicates share input windows across readers, including
            # when they are the only operand left. Cheap scans keep one cursor
            # unless slicing is necessary to let queued operands make progress.
            window_scope = scope if costs[node][0] or len(predicates) > SQL_READERS._max_workers else None
            readers[node] = readers_stack.enter_context(
                prefetch_sql(rows, self.stop_event, ready, scope=window_scope, concurrency=concurrency),
            )
        emitted = set()
        while readers and self.active():
            ready.clear()
            progressed = False
            for node, reader in tuple(readers.items()):
                page = reader()
                if page is None:
                    del readers[node]
                    complete.add(node)
                    candidates = bounds(tree)
                    if candidates is not None and len(candidates) <= PAGE_SIZE:
                        # Completed selective operands bound the whole Boolean
                        # expression, including unions of sparse AND branches.
                        # Cancel broad scans and group the remaining point checks
                        # by unresolved proof; completed work is never repeated.
                        readers_stack.close()
                        groups = defaultdict(list)
                        for pk in candidates - emitted:
                            predicate = residual(tree, pk)
                            if predicate is not False:
                                groups[Q() if predicate is True else predicate].append(pk)
                        for predicate, ids in groups.items():
                            rows = scope.filter(pk__in=ids).filter(predicate)
                            rows.query._candidate_row = True
                            activity = "json" if sql_predicate_cost(predicate)[0] else "sql"
                            yield from self.sql_rows(rows.order_by().values_list("pk", flat=True).iterator(chunk_size=1), activity=activity)
                        return
                    progressed = True
                    continue
                progressed |= bool(page)
                seen[node].update(page)
                bounded = bounds(tree, set(page))
                assert bounded is not None
                matches = bounded - emitted
                emitted.update(matches)
                yield from matches
            if not progressed:
                activity = "json" if any(costs[node][0] for node in readers) else "sql"
                with self.phase(activity, started=started):
                    ready.wait(0.1)

    def witnesses(self, predicate, *, indexed=False):
        # No sort is requested in this lane. Let the DB walk its chosen index
        # and return the first row without building a temporary sort table.
        scope = self.index_probe_scope if indexed else self.scope
        rows = scope.filter(predicate).order_by().values_list("pk", flat=True)
        # The AND proof above has already bounded each index seek. Check its
        # siblings on those IDs without building complete plugin posting sets.
        if indexed and getattr(self.tree, "op", None) == "and" and self.indexed_evidence:
            rows.query._candidate_row = True
        return rows

    def indexed_waves(self, predicate):
        # SQLite can turn A OR B into a full snapshot scan even when both
        # alternatives have an index. Each outer disjunct is a sufficient
        # proof; keep AND and negated groups together. Seek direct keys before
        # materializing a subquery such as the set of matching hostnames.
        waves = [predicate]
        if predicate.connector == Q.OR and not predicate.negated:
            waves = [Q(child) for child in predicate.children]
            waves.sort(key=lambda wave: any(isinstance(value, QuerySet) for value in wave.flatten()))
        return waves

    def indexed_witnesses(self, predicate):
        waves = self.indexed_waves(predicate)
        seen = set()
        # A second page can be requested while the remaining SQL is running.
        # Keep the exclusion list bounded for the exhaustive pass below.
        limit = 2 * PAGE_SIZE
        for wave in waves:
            if not self.active():
                return
            for pk in self.witnesses(wave, indexed=True)[:limit].iterator(chunk_size=1):
                if not self.active():
                    return
                if pk not in seen:
                    seen.add(pk)
                    yield pk
                    if len(seen) == limit:
                        return

    def ranked_metadata(self, terms, certain, scope):
        # Rank within the current SQL window. A bounded first window and ready
        # index results precede the remaining catalog, rather than waiting for
        # a globally ranked metadata scan before publishing the first page.
        remaining = scope.order_by()
        hosts = []
        for term in terms:
            # A single label appears unchanged in the stored reversed hostname.
            # Cross-label substrings need the display-order database function.
            if term.value.isascii() and term.value.isalnum():
                hosts.append(Q(reversed_domain__icontains=term.value))
            else:
                hosts.append(self.scope.model.objects.domain_rule_q("icontains", term.value))
        tiers = [Q(*hosts, _connector=Q.OR)]
        tiers.extend(Q(*(substring(field, t.value) for t in terms), _connector=Q.OR) for field in ("url", "title"))
        rank = Case(*(When(tier, then=Value(i)) for i, tier in enumerate(tiers)), default=Value(len(tiers)))
        later = [[] for _ in tiers]
        # SQL evaluates the rank only for matches. Keep their IDs by tier so
        # host matches stream immediately without a catalog-wide ORDER BY.
        rows = remaining.filter(certain).values_list("pk", rank)
        for pk, priority in self.sql_rows(rows.iterator(chunk_size=1)):
            if not self.active():
                return
            if priority:
                later[priority - 1].append(pk)
            else:
                yield pk
        for group in later:
            for pk in group:
                if not self.active():
                    return
                yield pk

    def indexed_hits(self, stack, qs, flags, words, confirmed, ready_event):
        from archivebox.search.views import normalize_search_result_id

        if (
            not words
            or not self.backend
            or self.backend.config.search_scan
            or not get_plugin_catalog().command(self.backend.name, "search")
        ):
            return ()
        app = get_plugin_app(self.backend.name)
        pages = getattr(app, "search_word_pages", None)
        if not (
            pages
            and self.streaming
            and set(self.terms).difference(self.sql) == set(words)
            and not any(term in words for term in positive_terms(self.tree, negated=True))
        ):
            # Non-enumerable and negative branches still require candidate
            # verification. Retain their bounded native or command hints.
            return chain.from_iterable(self.word_postings(qs, flags, word, 500 // len(words), confirmed) for word in words)

        remaining = iter(words)
        pending = {}
        started = {}
        handshake = []

        def observed_handshake(connected):
            # The index worker only records its socket wait. Unrelated SQL
            # between prefetch and consumption must not use the fallback budget.
            assert self.backend_started is not None
            handshake.append((connected, time.monotonic() - self.backend_started))

        def start_word():
            word = next(remaining, None)
            if word is None:
                return
            native = pages
            options = {"environ": self.env, "timeout": MAX_SECONDS}
            if (
                self.backend_started is None
                and self.search_fallback
                and (observed := getattr(app, "search_word_pages_with_availability", None))
            ):
                self.backend_started = time.monotonic()
                native = observed
                options["observe"] = observed_handshake
            pending[word] = stack.enter_context(prefetch_pages(native(word.value, **options), ready_event))
            started[word] = time.monotonic()

        # Give every operand one pending page; the shared executor bounds
        # actual concurrency. A third AND operand must not wait for either
        # broad sibling to exhaust its posting list before contributing proof.
        for _ in words:
            start_word()

        def matches():
            while pending and self.active() and self.backend_handshake is not False:
                ready = []
                for word, iterator in tuple(pending.items()):
                    if not self.active():
                        return
                    try:
                        with self.phase("provider", self.backend.name, timeout=MAX_SECONDS, started=started[word]):
                            try:
                                page = next(iterator, None)
                            finally:
                                if handshake:
                                    connected, elapsed = handshake.pop()
                                    self.backend_started = time.monotonic() - elapsed
                                    self.observe_backend(connected)
                    except (ImportError, OSError, ValueError, TypeError, KeyError, SubprocessError, RuntimeError):
                        logger.warning("Search postings unavailable", exc_info=True)
                    else:
                        if page is not None:
                            if page:
                                started[word] = time.monotonic()
                            ids = dict.fromkeys(pk for item in page if (pk := normalize_search_result_id(item)) and pk not in confirmed)
                            # Combine both ready posting pages before checking
                            # candidates. An AND already proved by the index
                            # must not traverse JSON to rediscover its sibling.
                            self.word_hits[word].update(ids)
                            ready.append((word, ids))
                            continue
                        if self.backend_handshake is not False:
                            self.exhausted_words.add(word)
                    del pending[word]
                    del started[word]
                    if self.backend_handshake is not False:
                        start_word()
                for word, ids in ready:
                    for batch in batched((pk for pk in ids if pk not in confirmed), PAGE_SIZE):
                        yield from self.confirm_postings(batch, word)
                yield None

        return matches()

    def word_postings(self, qs, flags, word, limit, confirmed):
        from archivebox.search.views import normalize_search_result_id

        command = get_plugin_catalog().command(self.backend.name, "search")
        if not command or not self.active():
            return
        timeout = MAX_SECONDS if self.streaming else max(0.01, self.deadline - time.monotonic())
        # Some providers can answer a word in one cheap call inside the web
        # worker. Its positives need no second subprocess to verify the same
        # term. Legacy search commands supply hints for candidate verification.
        app = get_plugin_app(self.backend.name)
        lookup = getattr(app, "search_word_hits", None)
        options = {"environ": self.env, "timeout": timeout}
        if self.backend_handshake is False:
            return
        # Observe the existing first lookup, never a separate probe or a
        # substitute for complete pages. A subsequent error is not downtime.
        if self.backend_started is None and self.search_fallback and (observed := getattr(app, "search_word_hits_with_availability", None)):
            self.backend_started = time.monotonic()
            options["observe"] = self.observe_backend
            lookup = observed
        postings = None
        if lookup:
            try:
                with self.phase("provider", self.backend.name, timeout=timeout):
                    postings = lookup(word.value, **options)
            except (ImportError, OSError, RuntimeError, ValueError) as err:
                logger.warning("In-process search unavailable: %s", type(err).__name__)
        confirmed_word = postings is not None
        if not self.active():
            return
        if postings is None:
            postings = iter_backend_content_ids(
                command,
                word.value,
                environ=self.env,
                timeout=timeout,
                stop_event=self.stop_event,
            )
        if self.progress:
            postings = self.progress.reading(postings, "provider", self.backend.name, timeout=timeout)
        visited = set()
        try:
            bounded = islice(postings, limit)
            # Start verifying a handful before decoding all the output-file
            # metadata for a full index page. Command-only providers retain
            # larger batches to amortize their candidate subprocess startup.
            first = tuple(islice(bounded, 8)) if confirmed_word else ()
            batches = batched(bounded, PAGE_SIZE)
            if first:
                batches = chain((first,), batches)
            for batch in batches:
                ids = dict.fromkeys(
                    pk for item in batch if (pk := normalize_search_result_id(item)) and pk not in visited and pk not in confirmed
                )
                visited.update(ids)
                if confirmed_word:
                    yield from self.confirm_postings(ids, word)
                else:
                    by_id = {row.pk.hex: row for row in self.sql_rows(qs.select_related(None).only("pk").filter(pk__in=ids))}
                    self.hinted_ids.update(dict.fromkeys(by_id[pk].pk for pk in ids if pk in by_id))
                    yield from self.page([by_id[pk] for pk in ids if pk in by_id], flags, index_only=True)
                if not self.active():
                    break
        except (ImportError, OSError, ValueError, TypeError, KeyError, SubprocessError, RuntimeError) as err:
            stderr = getattr(err, "stderr", "") or ""
            if isinstance(stderr, bytes):
                stderr = stderr.decode(errors="replace")
            logger.warning("Search postings unavailable: %s\n%s", err, stderr, exc_info=True)
        finally:
            if close := getattr(postings, "close", None):
                close()

    def confirm_postings(self, ids, word=None):
        # A confirmed posting makes its word true in the whole expression.
        # Simplifying first avoids touching tags, output JSON, or the disk to
        # prove branches that can no longer affect this candidate's membership.
        groups = defaultdict(list)
        for pk in ids:
            known = tuple(term for term, hits in self.word_hits.items() if term != word and pk in hits)
            groups[known].append(pk)
        plans = []
        for known, group in groups.items():
            expr = simplify(self.tree, dict.fromkeys((*known, word) if word is not None else known, True))
            if isinstance(expr, bool):
                certain, possible = expr, expr
            else:
                # Once only SQL operands remain, another index page cannot
                # resolve them. Verify this bounded candidate set now instead
                # of waiting for a broad posting list to finish. Otherwise keep
                # expensive proofs deferred while independent index facts arrive.
                cost = None if all(term in self.sql or term in self.exhausted_words for term in leaves(expr)) else (0, math.inf, math.inf)
                certain, possible = sql_bounds(expr, self.sql, self.evidence, max_cost=cost)
            if possible is not False:
                cost = max(sql_predicate_cost(certain), sql_predicate_cost(possible))
                plans.append((cost, group, certain, possible))
        for _, group, certain, possible in sorted(plans, key=lambda plan: plan[0]):
            matches = {}
            # Use the permission scope, not the full possible predicate: the
            # latter can reintroduce expensive conditions deferred by the cost
            # bounds above. Unresolved scoped rows are retained in hinted_ids.
            rows = self.scope.filter(pk__in=group).order_by()
            # A provider page already supplies point keys. Checking its own
            # manifests/tags avoids rebuilding whole-index posting sets per page.
            rows.query._candidate_row = True
            if isinstance(possible, Q):
                rows = rows.filter(possible)
            # The scope and any remaining SQL-only condition are checked in
            # one query. Unknowns can use this posting with a later index or
            # file result, but must not appear in the stream until confirmed.
            if certain == possible:
                proven = Value(True)
            elif isinstance(certain, Q):
                proven = Case(When(certain, then=Value(True)), default=Value(False))
            else:
                proven = Value(certain)
            for pk, hit in self.sql_rows(rows.values_list("pk", proven)):
                self.hinted_ids[pk] = None
                if word is not None:
                    self.word_hits[word].add(pk.hex)
                if hit:
                    matches[pk.hex] = pk
            yield from (matches[pk] for pk in group if pk in matches)

    def page(self, page, flags, *, index_only=False, offset=None):
        pending, rows = {}, {}
        for snap in page:
            pk = snap.pk.hex
            values = {term: getattr(snap, name) for name, term in flags.items() if term in self.sql or getattr(snap, name)}
            values.update((term, True) for term, ids in self.word_hits.items() if pk in ids)
            expr = simplify(self.tree, values)
            if expr is True:
                yield snap.pk
            elif expr is not False:
                rows[pk], pending[pk] = snap, expr
        # Only the final candidate pass advances the counter. Index hints and
        # nested source lookups can revisit a row or use a different scope.
        unchecked = set(pending) if self.progress and offset is not None else None

        def checked(pk=None):
            if unchecked is not None and offset is not None and self.progress is not None:
                unchecked.discard(pk)
                self.progress.checked = offset + len(page) - len(unchecked)

        checked()
        if not pending or not self.active():
            self.partial |= bool(pending)
            return
        # Different OR branches can leave different expensive operands for
        # different rows. Only ask about predicates that could affect each row.
        groups = defaultdict(dict)
        for pk, expr in pending.items():
            # An exhausted native stream already supplied every available
            # positive for this operand. Re-running its candidate command
            # cannot add evidence; absence still remains unknown, never false.
            required = tuple(dict.fromkeys(t for t in leaves(expr) if t.field in {"word", "literal"} and t not in self.exhausted_words))
            if required:
                groups[required][pk] = rows[pk]
        ranked = []
        for terms, batch in groups.items():
            backend = self.backend
            if self.backend_handshake is False:
                self.partial = True
                if index_only or not self.fallback_candidates or not self.scan_available():
                    continue
                backend = self.search_fallback
                batch = dict(islice(batch.items(), self.fallback_candidates))
                self.fallback_candidates -= len(batch)
            if not backend:
                continue
            try:
                for pk, answers, scores in self.provider(backend, terms, batch):
                    if pk not in pending:
                        continue
                    checked(pk)
                    expr = simplify(pending[pk], answers)
                    if isinstance(expr, bool):
                        del pending[pk]
                        if expr:
                            ranked.append((sum(scores.get(t, 0) for t in answers if answers[t]), rows[pk].pk))
                    else:
                        pending[pk] = expr
            except (OSError, ValueError, TypeError, KeyError, SubprocessError, RuntimeError) as err:
                if self.streaming:
                    raise
                stderr = getattr(err, "stderr", "") or ""
                if isinstance(stderr, bytes):
                    stderr = stderr.decode(errors="replace")
                logger.warning("Search provider %s unavailable: %s\n%s", backend.name, err, stderr, exc_info=True)
        # Reorder only confirmed hits in this index page. Never hold file
        # hits for ranking or move a result the browser already received.
        yield from (pk for _, pk in sorted(ranked, key=lambda match: -match[0]))
        if index_only:
            # Unknowns remain eligible for verification in the regular
            # page pass. Do not start disk I/O while delivering index hits.
            return
        outgoing = [rows[pk] for pk, expr in pending.items() if any(term.field == "linksto" for term in leaves(expr))]
        for snapshot, urls, done in self.link_rows(outgoing):
            pk = snapshot.pk.hex
            checked(pk)
            expr = pending[pk]
            answers = {}
            for term in dict.fromkeys(leaves(expr)):
                if term.field == "linksto":
                    pattern = literal_pattern(term.value)
                    hit = any(pattern.search(url) for url in urls)
                    if hit or done:
                        answers[term] = hit
            expr = simplify(expr, answers)
            if isinstance(expr, bool):
                del pending[pk]
                if expr:
                    yield snapshot.pk
            else:
                pending[pk] = expr
        for pk, expr in list(pending.items()):
            for term in tuple(dict.fromkeys(leaves(expr))):
                if term.field == "linkedfrom":
                    if term not in self.reverse:
                        for _ in self.target_batches(term):
                            pass
                    urls, done = self.reverse[term]
                    hit = rows[pk].url in urls
                else:
                    continue
                if hit or done:
                    expr = simplify(expr, {term: hit})
                if isinstance(expr, bool):
                    break
            if expr is True:
                yield rows[pk].pk
            if isinstance(expr, bool):
                del pending[pk]
            else:
                pending[pk] = expr
        self.partial |= bool(pending)
