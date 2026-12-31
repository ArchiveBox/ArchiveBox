"""Plan one search against an already permission-filtered Snapshot queryset."""

from threading import Event
import json
import logging
import math
import shutil
import subprocess
import sys
import time
import threading
from collections import Counter
from functools import cached_property
from itertools import batched, islice
from operator import attrgetter
from pathlib import Path
from subprocess import SubprocessError

from django.db import connections
from django.core.exceptions import ValidationError
from django.db.models import Exists, OuterRef, Q

from django_abx_search.backends import normalize_search_backend_name, normalize_uuid
from django_abx_search.pagination.prefetch import PAGE_SIZE
from django_abx_search.language.execution import ProviderSearch

from archivebox.config.common import get_config
from archivebox.config.constants import CONSTANTS
from archivebox.core.tag_util import tag_assignments_matching
from archivebox.plugins.discovery import get_plugin_app, get_plugin_catalog, get_search_backends
from archivebox.plugins.host import plugin_command_env
from archivebox.search.backends import get_backend, iter_backend_content_ids
from django_abx_search.language import Term, positive_terms, has_uppercase, leaves, literal_pattern, simplify, substring
from archivebox.search.language import (
    OPERATORS,
    owner_predicate,
    parse,
    plugin_operators,
    sql_bounds,
    sql_leaf,
    grouped_predicates,
    tags_predicate,
    text_metadata,
    url_prefix_upper_bound,
    url_substring_hint,
)

logger = logging.getLogger(__name__)
# External work is shared by every Boolean branch. Metadata-only queries remain
# ordinary lazy Django queries and never consume this file budget.
DISK_LIMITS = {"files": 96, "entries": 512, "bytes": 4 << 20}
MAX_SECONDS = 8.0
SCAN_SECONDS = 2.0
SEARCH_FALLBACK_CANDIDATES = 32
# Only external work competes for these slots. A missing or slow mounted drive
# must not block ordinary metadata searches or multiply disk load per browser.
EXTERNAL_SLOTS = threading.BoundedSemaphore(2)
STALL_SECONDS = 30.0
BUILTIN_TERMS = OPERATORS.keys() | {"word", "literal"}
OPERATOR_SCOPE_LIMIT = 65536
OPERATOR_RESULT_LIMIT = 256


def sql_reader_limit():
    from django.conf import settings
    from archivebox.workers.resource_admission import resource_admission

    headroom = resource_admission.memory_headroom(
        minimum_free=settings.CONFIG.MEMORY_MIN_FREE,
        include_swap=False,
        respect_high=True,
    )
    # Two readers per effective CPU overlap disk waits. Reserve twice the
    # SQLite connection cache per reader for query state and result buffers.
    return min(math.ceil(resource_admission.cpu_capacity()) * 2, headroom // (256 << 20))


def sql_snapshot_search(scope, query, *, public=False, ranked=False, settled=False):
    """Return a lazy metadata queryset, or defer external work and syntax errors to the stream."""
    try:
        return SnapshotSearch(scope, query, public=public).sql_queryset(ranked=ranked, settled=settled)
    except (ValueError, ValidationError):
        return None


class SnapshotSearch(ProviderSearch):
    timeout = MAX_SECONDS
    scan_exempt_fields = {"linksto", "linkedfrom"}
    candidate_related = ("crawl__created_by",)
    candidate_fields = ("pk", "title", "url", "fs_version", "timestamp", "created_at", "bookmarked_at", "crawl__created_by__username")

    ranked_fields = ("meta", "url")
    priority_orderings = {"meta": ("url", "pk")}
    key = attrgetter("hex")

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
        self.normalize = normalize_uuid
        tree = parse(query)
        terms = tuple(dict.fromkeys(leaves(tree)))
        self.operator_terms = {t: plugin_operators()[t.field][0] for t in terms if t.field not in BUILTIN_TERMS and "__" not in t.field}
        if self.operator_terms:
            if public:
                raise ValueError("Plugin search operators are available only in administrative searches")
            if any(t in self.operator_terms for t in positive_terms(tree, negated=True)):
                raise ValueError("Plugin search operators cannot be negated")
        if rules is None and any(t.field == "folder" or "__" in t.field for t in terms):
            from archivebox.core.smart_folders import RuleQuery

            rules = RuleQuery(scope=scope)
        super().__init__(
            scope,
            tree,
            lambda term: sql_leaf(term, scope.db, rules=rules, stack=stack, public=public),
            count_field="url",
            group=grouped_predicates,
            stop_event=stop_event,
            streaming=streaming,
            progress=progress,
            reader_limit=sql_reader_limit,
        )
        if self.uses_count and rules is not None:
            rules.uses_url_count = True
        self.evidence = {t: text_metadata(t, public=public) for t in self.terms if t.field in {"word", "literal"} and t not in self.sql}
        self.url_hints = {}
        for term in self.terms:
            if term in self.indexed_evidence:
                continue
            if term.field == "tags":
                # An exact spelling is sufficient evidence for its substring.
                # Keep the complete predicate for other spellings and overlaps.
                self.indexed_evidence[term] = tags_predicate(term, exact=True)
                continue
            if term.field in {"meta", "title", "owner"}:
                # A prefix alone cannot prove a suffix or whole-field match.
                if not term.lookup:
                    self.indexed_evidence[term] = self.metadata_hints(term, public=public)
                continue
            if term.field not in {"url", "word", "literal", "linkedfrom", "linksto"}:
                continue
            hint = url_substring_hint(term.value, scope.db)
            if hint is not None:
                self.url_hints[term] = hint
            if term.field in {"url", "word", "literal"}:
                if hint is not None:
                    self.indexed_evidence[term] = hint & substring("url", term)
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
        self.usage = Counter()
        # Replace the pair together so the HTTP stream always samples one batch.
        self.archive_batch = (0, 0)
        self.page_cache = {}
        if isinstance(self.tree, Term) and self.tree.field == "linkedfrom":
            self.extra_hits = self.reverse_hits
        self.reverse = {}
        self.legacy_hits = {}
        self.allow_search_fallback = allow_search_fallback and streaming and not public
        self.fallback_candidates = SEARCH_FALLBACK_CANDIDATES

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

    @cached_property
    def index(self):
        # Command-only indexes still supply hints even without a Python module.
        if not get_plugin_catalog().command(self.backend.name, "search"):
            return None
        return get_plugin_app(self.backend.name) or self.backend

    def content_ids(self, word, timeout):
        command = get_plugin_catalog().command(self.backend.name, "search")
        return iter_backend_content_ids(command, word.value, environ=self.env, timeout=timeout, stop_event=self.stop_event)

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
        paths = {snapshot.pk: self.outlink_paths(snapshot, root) for snapshot in snapshots if snapshot.pk not in self.page_cache}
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
                if snapshot.pk not in self.page_cache:
                    result = None
                    if records is not None and paths[snapshot.pk] is not None:
                        try:
                            result = next(records, None)
                        except (SubprocessError, ValueError, OSError):
                            pass
                    if result is None:
                        self.page_cache[snapshot.pk] = set(), False
                    else:
                        self.usage.update(result["usage"])
                        self.page_cache[snapshot.pk] = set(result["links"]), result["complete"]
                yield snapshot, *self.page_cache[snapshot.pk]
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
        return scope.order_by().filter(substring("url", term), Q(url__istartswith="http://") | Q(url__istartswith="https://"))

    def sources(self, term):
        qs = (
            self.link_endpoints(term)
            .select_related(None)
            .select_related("crawl__created_by")
            .only("pk", "url", "fs_version", "timestamp", "bookmarked_at", "created_at", "crawl__created_by__username")
        )
        if self.streaming and term in self.url_hints:
            # Captures with no parent edges still have plugin outputs. Read
            # the first indexed source page before searching unrelated URLs.
            first = list(qs.filter(self.url_hints[term])[:PAGE_SIZE])
            yield from first
            qs = qs.exclude(pk__in=[snap.pk for snap in first])
        for _, page in self.candidate_pages(qs):
            yield from page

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
            records = self.sqlite_scope_records(
                lookup,
                authorized,
                term,
                environment,
                slots=EXTERNAL_SLOTS,
                backend=backend,
                limit=OPERATOR_RESULT_LIMIT,
            )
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
        yield from self.ranked_hits(scope, records, candidates=candidates, limit=OPERATOR_RESULT_LIMIT)

    def stream(self):
        if self.operator_terms:
            return self.operator_hits()
        return super().stream()

    def reverse_hits(self, confirmed):
        # Parsed destinations are exact saved URLs. Probe the URL
        # index within scope without rerunning the source search for
        # every file batch. target_batches already deduplicates URLs.
        for targets in self.target_batches(self.tree, report_sources=True):
            for batch in batched(targets, 256):
                for pk in self.sql_rows(self.scope.filter(url__in=batch).order_by().values_list("pk", flat=True)):
                    if pk.hex not in confirmed:
                        yield pk
        self.partial |= not self.reverse[self.tree][1]

    def ranked_metadata(self, terms, certain, scope):
        # Rank within the current SQL window. A bounded first window and ready
        # index results precede the remaining catalog, rather than waiting for
        # a globally ranked metadata scan before publishing the first page.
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
        return self.ranked_rows(scope, certain, tiers)

    def remaining_hits(self, rows, pending, checked):
        outgoing = [rows[pk] for pk, expr in pending.items() if any(term.field == "linksto" for term in leaves(expr))]
        for snapshot, urls, done in self.link_rows(outgoing):
            pk = snapshot.pk.hex
            checked(pk)
            expr = pending[pk]
            answers = {}
            for term in dict.fromkeys(leaves(expr)):
                if term.field == "linksto":
                    pattern = literal_pattern(term)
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
