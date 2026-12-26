"""Snapshot search expressions shared by web, API, CLI and Smart Folders."""

from typing import Any, cast
import json
import logging
import sys
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache, reduce
from operator import and_, or_

from django.db import connections
from django.db.models import (
    BinaryField,
    BooleanField,
    Case,
    Exists,
    Func,
    JSONField,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    TextField,
    Value,
    When,
)
from django.db.models.expressions import RawSQL
from django.db.models.functions import Cast, Coalesce, Length, Lower, StrIndex
from django.db.models.fields.json import HasKeyLookup
from django.db.models.lookups import Exact, GreaterThan, IContains, IRegex, Regex
from django.db.models.sql import Query
from django.db.models.sql.where import WhereNode

from archivebox.config import CONSTANTS
from archivebox.core.models import ArchiveResult, Snapshot, SnapshotQuerySet
from archivebox.core.tag_util import tag_assignments_matching

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Term:
    field: str
    value: str
    items: tuple = ()


@dataclass(frozen=True)
class Expr:
    op: str
    args: tuple


# Scan at the current offset. In particular, an unclosed literal must fail
# there instead of restarting a search at each escaped quote inside it.
TOKEN = re.compile(r'\s+|[()~]|[^\s()~"]+')
UNQUOTED_ITEM = re.compile(r'[^",\s]+')
JSON_STRING = json.JSONDecoder()
ALIASES = {"tag": "tags", "site": "domain", "linkedto": "linksto"}
PUBLIC_ADVANCED_FIELDS = {"title", "url", "bookmarked_at", "created_at", "status", "permissions", "tags__name", "domain", "output_size"}
OPERATORS = {
    "folder": ("folder", "Folder name or nested path"),
    "tags": ("tag", "Tag name contains this text"),
    "plugins": ("puzzle", "Successful plugin name contains this text"),
    "owner": ("user", "Username contains this text"),
    "domain": ("globe", "Website domain contains this text"),
    "url": ("link", "Snapshot URL contains this text"),
    "after": ("calendar", "Bookmarked on or after a date"),
    "before": ("calendar", "Bookmarked before a date"),
    "bookmarked": ("calendar", "Bookmarked in a year, month or day"),
    "status": ("check", "Snapshot state"),
    "filetype": ("file", "Saved file type or extension"),
    "permissions": ("lock", "Snapshot visibility"),
    "title": ("type", "Title contains this text"),
    "meta": ("database", "Search database metadata"),
    "linksto": ("out", "Outgoing URL contains this text."),
    "linkedfrom": ("link", "Source URL contains this text."),
}


@lru_cache(maxsize=1)
def plugin_operators():
    from archivebox.plugins.discovery import get_plugin_catalog

    catalog = get_plugin_catalog()
    registered, duplicates = {}, set()
    for plugin in catalog.values():
        operators = plugin.manifest.get("search_operators")
        if operators is None:
            continue
        if not isinstance(operators, dict) or not catalog.command(plugin.name, "search_scope"):
            logger.warning("Ignoring invalid search operator declarations for %s", plugin.name)
            continue
        for key, display in operators.items():
            if (
                not re.fullmatch(r"[a-z][a-z0-9_]*", key)
                or "__" in key
                or key in (OPERATORS.keys() | ALIASES.keys() | {"deep", "word", "literal"})
                or not isinstance(display, dict)
                or not all(isinstance(display.get(field), str) and display[field] for field in ("icon", "description"))
            ):
                logger.warning("Ignoring invalid search operator %r from %s", key, plugin.name)
                continue
            if key in registered or key in duplicates:
                registered.pop(key, None)
                duplicates.add(key)
                logger.warning("Ignoring duplicate search operator %r from %s", key, plugin.name)
                continue
            registered[key] = (plugin, display["icon"], display["description"])
    return registered


def parse(source):
    if len(source) > 4096:
        raise ValueError("Query exceeds 4096 characters")
    tokens = []
    end = 0
    while end < len(source):
        start = end
        if source[start] == '"':
            try:
                _, end = JSON_STRING.raw_decode(source, start)
            except ValueError as error:
                raise ValueError(f"Invalid quoted text at {start}") from error
        else:
            match = TOKEN.match(source, start)
            if match is None:
                raise ValueError(f"Invalid token at {start}")
            end = match.end()
        token = source[start:end]
        if not token.isspace():
            tokens.append((token, start, end))
    if not tokens or len(tokens) > 128:
        raise ValueError("Empty, incomplete, or overlong query")
    i = 0

    def peek():
        return tokens[i][0] if i < len(tokens) else None

    def primary():
        nonlocal i
        word = peek()
        if word in (None, ")", "AND", "OR"):
            raise ValueError("Expected a search term")
        i += 1
        if word == "~":
            return Expr("not", (primary(),))
        if word == "(":
            node = disjunction()
            if peek() != ")":
                raise ValueError("Expected closing parenthesis")
            i += 1
            return node
        if word.startswith('"'):
            return Term("literal", json.loads(word))
        field, sep, value = word.partition(":")
        if not sep or word.lower().startswith(("https://", "http://")):
            return Term("word", word)
        field = field.lower()
        field = ALIASES.get(field) or field
        if (
            field != "deep"
            and field not in OPERATORS
            and not re.fullmatch(r"[a-z][a-z0-9_.]*__[a-z_]+", field)
            and field not in plugin_operators()
        ):
            raise ValueError(f"Unknown field {field}")
        if field in ("tags", "plugins", "filetype"):
            # A quoted list item can contain commas, spaces or colons. Split
            # before decoding quotes; splitting the decoded value loses that boundary.
            start = tokens[i - 1][1] + word.index(":") + 1
            while i < len(tokens) and tokens[i][1] == tokens[i - 1][2] and peek() not in ("(", ")", "~"):
                i += 1
            raw = source[start : tokens[i - 1][2]]
            values = []
            cursor = 0
            while cursor < len(raw):
                if raw[cursor] == '"':
                    part, cursor = JSON_STRING.raw_decode(raw, cursor)
                else:
                    item = UNQUOTED_ITEM.match(raw, cursor)
                    if not item:
                        raise ValueError(f"Invalid {field} list")
                    part, cursor = item[0], item.end()
                if not part or len(values) == 100:
                    raise ValueError(f"Use between 1 and 100 nonempty values for {field}")
                values.append(part)
                if cursor == len(raw):
                    break
                if raw[cursor] != "," or cursor + 1 == len(raw):
                    raise ValueError(f"Invalid {field} list")
                cursor += 1
            if not values:
                raise ValueError(f"Invalid {field} list")
            decoded = ",".join(values)
            return Term(
                field,
                decoded,
                tuple(values) if any("," in part for part in values) else (),
            )
        if not value and (quoted := peek()) and quoted.startswith('"') and tokens[i][1] == tokens[i - 1][2]:
            value = json.loads(quoted)
            if field == "deep":
                field = "literal"
            i += 1
        if not value:
            raise ValueError(f"Empty {field}")
        # Bookmarked searches from the old UI now use ordinary indexed text.
        return Term("word" if field == "deep" else field, value)

    def conjunction():
        nonlocal i
        terms = [primary()]
        while peek() not in (None, ")", "OR"):
            if peek() == "AND":
                i += 1
            terms.append(primary())
        return terms[0] if len(terms) == 1 else Expr("and", tuple(terms))

    def disjunction():
        nonlocal i
        terms = [conjunction()]
        while peek() == "OR":
            i += 1
            terms.append(conjunction())
        return terms[0] if len(terms) == 1 else Expr("or", tuple(terms))

    tree = disjunction()
    if peek() is not None or any(not t.value for t in leaves(tree)):
        raise ValueError("Unexpected token or empty literal")
    if any("\x00" in term.value or re.search(r"[\ud800-\udfff]", term.value) for term in leaves(tree)):
        raise ValueError("Search values must contain valid text")
    return tree


def leaves(node):
    if isinstance(node, bool):
        return
    if isinstance(node, Term):
        yield node
    else:
        for arg in node.args:
            yield from leaves(arg)


def simplify(node, values):
    """Keep unverified leaves symbolic so a missing artifact cannot prove NOT."""
    if isinstance(node, Term):
        return values.get(node, node)
    if isinstance(node, bool):
        return node
    args = [simplify(arg, values) for arg in node.args]
    if node.op == "not":
        child = args[0]
        if isinstance(child, bool):
            return not child
        if isinstance(child, Expr):
            if child.op == "not":
                return child.args[0]
            # Push NOT through groups without distributing AND over OR. This
            # exposes contradictory operands while keeping tree size linear.
            return simplify(Expr("or" if child.op == "and" else "and", tuple(Expr("not", (arg,)) for arg in child.args)), {})
        return Expr("not", (child,))
    decisive = node.op == "or"
    args = [part for arg in args for part in (arg.args if isinstance(arg, Expr) and arg.op == node.op else (arg,))]
    # A sibling must be true in AND (false in OR) for another branch to matter.
    # Substitute only these logical requirements, never an index omission.
    facts = {}
    for arg in args:
        term = arg if isinstance(arg, Term) else arg.args[0] if isinstance(arg, Expr) and arg.op == "not" else None
        if isinstance(term, Term):
            value = not decisive if isinstance(arg, Term) else decisive
            if term in facts and facts[term] != value:
                return decisive
            facts[term] = value
    if facts:
        args = [simplify(arg, facts) if isinstance(arg, Expr) and arg.op != "not" else arg for arg in args]
    if decisive in args:
        return decisive
    remaining = tuple(dict.fromkeys(a for a in args if not isinstance(a, bool)))
    if not remaining:
        return not decisive
    return remaining[0] if len(remaining) == 1 else Expr(node.op, remaining)


def sql_predicate_cost(predicate):
    """Prefer column checks over related-row probes and JSON iteration within each WHERE group."""
    # Inspect the actual proof: a metadata term can compile to a simple
    # hostname seek in one wave and recursive JSON traversal in the next.
    json_iterations = subqueries = expressions = 0

    def count(expr):
        nonlocal json_iterations, subqueries, expressions
        expressions += 1
        # Expressions own the cost of operations hidden inside their SQL.
        # Composing an operator must not require teaching the scheduler its
        # class name, field name, or JSON key/value matching semantics.
        iteration_cost, query_cost, expression_cost = getattr(expr, "sql_cost", (0, 0, 0))
        json_iterations += iteration_cost + isinstance(expr, HasKeyLookup)
        subqueries += query_cost
        expressions += expression_cost
        if isinstance(expr, QuerySet):
            expr = expr.query
        if isinstance(expr, Query):
            subqueries += 1
            count(expr.where)
            for child in (*expr.select, *expr.annotation_select.values()):
                count(child)
        elif isinstance(expr, (Q, WhereNode)):
            for child in expr.children:
                count(child)
        elif isinstance(expr, tuple) and len(expr) == 2 and isinstance(expr[0], str):
            count(expr[1])
        elif get_cost := getattr(expr, "get_cost_expressions", None):
            for child in get_cost():
                count(child)
        elif get_sources := getattr(expr, "get_source_expressions", None):
            for child in get_sources():
                count(child)

    count(predicate)
    return json_iterations, subqueries, expressions


def sql_predicate_bounds(predicate, max_cost):
    """Keep cheap proofs of a SQL operator without evaluating its expensive branches."""
    if max_cost is None or sql_predicate_cost(predicate) <= max_cost:
        return predicate, predicate
    if not isinstance(predicate, Q) or predicate.connector not in {Q.AND, Q.OR}:
        return False, True
    bounds = [sql_predicate_bounds(child, max_cost) for child in predicate.children]

    def combine(parts):
        decisive = predicate.connector == Q.OR
        if any(part is decisive for part in parts):
            return decisive
        known = [part for part in parts if not isinstance(part, bool)]
        return Q(*known, _connector=predicate.connector) if known else not decisive

    lower, upper = (combine(parts) for parts in zip(*bounds)) if bounds else (True, True)
    # Unknown expensive work remains unknown under NOT. Negating only its
    # cheap candidate set would exclude valid results instead of delaying them.
    if predicate.negated:
        return tuple(not part if isinstance(part, bool) else ~part for part in (upper, lower))
    return lower, upper


def sql_bounds(node, sql, text=None, *, db=None, max_cost=None):
    """Bound membership before file/index I/O. NOT reverses possible and certain."""

    def visit(node, negated=False):
        if isinstance(node, bool):
            value = node != negated
            return value, value
        if isinstance(node, Term):
            if node in sql:
                bounds = sql_predicate_bounds(sql[node], max_cost)
            else:
                proof = (text or {}).get(node, False)
                bounds = (sql_predicate_bounds(proof, max_cost)[0], True)
            return tuple(not q if isinstance(q, bool) else ~q for q in reversed(bounds)) if negated else bounds
        if node.op == "not":
            return visit(node.args[0], not negated)

        # Push negation to the leaves using De Morgan's laws. Flatten only
        # associative groups: distributing AND over OR could grow exponentially.
        disjunction = (node.op == "or") != negated
        connector = Q.OR if disjunction else Q.AND
        args = node.args
        grouped = []
        if db:
            # Boolean simplification can turn NOT(OR) into an AND of negated
            # leaves. Both forms can share a single posting set.
            negated_members = node.op == "and"

            def alternatives(children):
                for child in children:
                    if isinstance(child, Expr) and child.op == node.op:
                        yield from alternatives(child.args)
                    else:
                        yield child

            args = list(alternatives(args))
            members = {
                arg: arg.args[0] if negated_members else arg
                for arg in args
                if not negated_members or (isinstance(arg, Expr) and arg.op == "not")
            }
            # Identical comparisons on alternative plugins need one scan of
            # ArchiveResult. Keep independent AND and negative lookups separate
            # because they may be witnessed by different hooks or snapshots.
            plugin_groups = {}
            for arg, term in members.items():
                leaf = sql.get(term)
                if not isinstance(leaf, Q) or leaf.negated or len(leaf.children) != 1:
                    continue
                proof = leaf.children[0]
                if isinstance(proof, _CandidateRowPredicate) and proof.plugin_filter:
                    plugin, path, comparison = proof.plugin_filter
                    plugin_groups.setdefault((path, comparison), {})[arg] = plugin
            for (path, comparison), plugins in plugin_groups.items():
                if len(plugins) < 2:
                    continue
                from archivebox.search.advanced import result_predicate

                predicate = result_predicate({"plugin__in": list(plugins.values())}, comparison, db, path=path)
                grouped.append(~predicate if negated != negated_members else predicate)
                args = [arg for arg in args if arg not in plugins]
            for field in ("domain", "tags"):
                terms = {
                    arg: term
                    for arg, term in members.items()
                    if isinstance(term, Term)
                    and term.field == field
                    and term in sql
                    # Several comma-separated tags require ALL of their
                    # assignments. They cannot join a single tag-name union.
                    and (field != "tags" or len(term.items or term.value.split(",")) == 1)
                }
                if len(terms) < 2:
                    continue
                if field == "domain":
                    predicate = domain_substring(",".join(term.value for term in terms.values()), db)
                else:
                    names = reduce(or_, (substring("name", (term.items or (term.value,))[0]) for term in terms.values()))
                    predicate = snapshots_with_matching_tags(names)
                grouped.append(~predicate if negated != negated_members else predicate)
                args = [arg for arg in args if arg not in terms]

        bounds = [visit(arg, negated) for arg in args]
        bounds.extend(sql_predicate_bounds(predicate, max_cost) for predicate in grouped)

        def combine(column):
            if any(part is disjunction for part in column):
                return disjunction
            parts = []
            for part in column:
                if isinstance(part, Q):
                    if part.children and not part.negated and part.connector == connector:
                        parts.extend(part.children)
                    else:
                        parts.append(part)
            if not parts:
                return not disjunction
            if len(parts) == 1 and isinstance(parts[0], Q):
                return parts[0]
            # Short-circuit inexpensive proofs/rejections first, including
            # siblings that were originally inside a parenthesized group.
            if len(parts) > 1:
                parts.sort(key=sql_predicate_cost)
            return Q(*parts, _connector=connector)

        lower = combine(tuple(pair[0] for pair in bounds))
        if all(pair[0] is pair[1] for pair in bounds):
            return lower, lower
        return lower, combine(tuple(pair[1] for pair in bounds))

    return visit(node)


def has_uppercase(value):
    # Each operator decides from its decoded value. Field names, Boolean
    # keywords and neighboring operands never affect the decision.
    return any(char.isupper() for char in value)


@lru_cache(maxsize=128)
def literal_pattern(value):
    return re.compile(re.escape(value), 0 if has_uppercase(value) else re.IGNORECASE)


class InsensitiveLiteral(Func):
    def __init__(self, *expressions, **extra):
        super().__init__(*expressions, output_field=BooleanField(), **extra)

    def as_sql(self, compiler, connection, function=None, template=None, arg_joiner=None, **extra_context):
        text, needle = self.get_source_expressions()
        return compiler.compile(IRegex(text, Value(re.escape(needle.value))))

    def as_sqlite(self, compiler, connection, **extra_context):
        text, needle = self.get_source_expressions()
        if not needle.value.isascii():
            return self.as_sql(compiler, connection)
        # SQLite's built-in lower() handles ASCII in C. Only non-ASCII
        # haystacks can need Django's Python Unicode regex after a miss.
        return compiler.compile(
            Case(
                When(GreaterThan(StrIndex(Lower(text), Value(needle.value.lower())), Value(0)), then=True),
                When(Exact(Length(text), Length(Cast(text, BinaryField()))), then=False),
                default=IRegex(text, Value(re.escape(needle.value))),
            ),
        )


def substring(field, value, *, match_case=None):
    if match_case is None:
        match_case = has_uppercase(value)
    text = Coalesce(field, Value(""), output_field=TextField())
    if match_case:
        return Q(GreaterThan(StrIndex(text, Value(value)), Value(0)))
    return Q(InsensitiveLiteral(text, Value(value)))


def domain_substring(value, db):
    from archivebox.core.domain_grouping import domain_authority_from_key
    from archivebox.misc.util import equivalent_urls

    from archivebox.core.models import SnapshotQuerySet

    hosts = cast(SnapshotQuerySet, Snapshot.objects.using(db))
    keys = hosts.none()
    point = Q(pk__in=[])
    matching = Q(pk__in=[])
    idn_terms = []
    for part in value.split(","):
        term = part.strip().lower()
        if not term:
            continue
        if term.startswith("*."):
            matching |= SnapshotQuerySet.domain_q(term)
            continue
        if not term.isascii() or "xn--" in term:
            idn_terms.append(term)
        elif re.fullmatch(r"[\w-]+", term):
            # Reversing labels and moving the port preserves a single
            # fragment. Read the hostname index without fetching URLs.
            keys |= hosts.filter(reversed_domain__icontains=term)
            point |= Q(reversed_domain__icontains=term)
        else:
            # A dot or colon can span labels or the port boundary; prove
            # the match against the authority in its original order.
            authority = hosts.domain_rule_q("icontains", term)
            keys |= hosts._domain_key_candidates(term).filter(authority)
            point |= authority
    if idn_terms:
        # Encoding a partial Unicode label changes its punycode. Compare the
        # two spellings of each distinct IDN host, never every snapshot URL.
        idns = hosts.filter(Q(reversed_domain__contains="xn--") | Q(reversed_domain__regex=r"[^\x01-\x7f]"))
        matched = []
        for key in idns.order_by("reversed_domain").values_list("reversed_domain", flat=True).distinct().iterator():
            spellings = equivalent_urls("//" + domain_authority_from_key(key))
            if any(term in spelling[2:].lower() for term in idn_terms for spelling in spellings):
                matched.append(key)
        matching |= Q(reversed_domain__in=matched)
    # An order-index probe already has the snapshot. Checking its hostname
    # avoids scanning the entire hostname index for each bounded probe.
    indexed = Q(reversed_domain__in=keys.order_by().values("reversed_domain").distinct())
    return matching | Q(_CandidateRowPredicate(indexed, point))


def url_substring_hint(value, db):
    """An indexed subset of URL matches. Always verify with the literal predicate."""
    if re.fullmatch(r"[\w-]+(?:\.[\w-]+)+", value):
        try:
            return SnapshotQuerySet.domain_q(f"*.{value}")
        except ValueError:
            return None
    if value.lower().startswith(("https://", "http://")):
        prefixes = (value,)
    elif re.match(r"^[\w-]+(?:\.[\w-]+)*(?:[/:?#]|$)", value):
        # An omitted scheme still allows two small seeks, including a partial
        # host or a host followed by a path. Other occurrences come later.
        prefixes = ("https://" + value, "http://" + value)
    else:
        return None
    return reduce(
        or_,
        (
            Q(url__gte=p, url__lt=url_prefix_upper_bound(p)) if connections[db].vendor == "sqlite" and p.isascii() else Q(url__startswith=p)
            for p in prefixes
        ),
    )


def url_prefix_upper_bound(prefix):
    return prefix[:-1] + chr(ord(prefix[-1]) + 1) if prefix else prefix


def json_substring_guard(column, params, needles, *, match_case, keys_only=False):
    # A string/boolean match needs these letters in the serialized JSON too,
    # unless an ASCII letter was escaped. Four letters exclude SQLite's numeric
    # renderings (including Inf). For case-insensitive matches, avoid I/K/S:
    # Python also folds dotted/dotless I, Kelvin sign and long S to those letters.
    # Other Unicode text cannot produce this anchor and need not trigger parsing.
    letters = "abcdefghijklmnopqrstuvwxyz" if match_case else "abcdefghjlmnopqrtuvwxyz"
    anchors = []
    unicode_case = False
    for needle in needles:
        # Object keys are always strings. A three-letter extension can
        # reject a whole manifest before json_each visits any paths.
        anchor = max(re.findall(f"[{letters}{letters.upper()}]+", needle), key=len, default="")
        if len(anchor) < (3 if keys_only else 4):
            # Keep the existing broad prefilter for words without a safe run
            # (e.g. coding). Such runs may also come from Unicode case folding.
            anchor = max(re.findall(r"[A-Za-z]{4,}", needle), key=len, default="")
            unicode_case |= bool(anchor)
        anchors.append(anchor)
    if not anchors or not all(anchors):
        return None
    clauses = [f"typeof({column}) != 'text'"]
    values = [*params]
    for anchor in dict.fromkeys(anchors):
        clauses.append(f"{column} LIKE %s")
        values.extend((*params, f"%{anchor}%"))
    clauses.append(f"{column} GLOB %s")
    values.extend((*params, r"*\u*" if unicode_case else r"*\u00[4-7][0-9A-Fa-f]*"))
    if unicode_case:
        clauses.append(f"length({column}) != length(CAST({column} AS BLOB))")
        values.extend((*params, *params))
    return f"({' OR '.join(clauses)})", tuple(values)


class ConfigContains(Func):
    """Django can address a known JSON path; here we need every scalar value."""

    arity = 2
    # Recursive scalar traversal cannot use an ordinary fixed-path lookup.
    # Costs are (JSON iterations, related queries, additional expression work).
    sql_cost = (1, 0, 0)

    def __init__(self, field, needle):
        self.needle = needle
        self.match_case = has_uppercase(needle)
        super().__init__(field, Value(re.escape(needle)), output_field=BooleanField())

    def as_sql(self, compiler, connection, function=None, template=None, arg_joiner=None, **extra_context):
        # Let Django qualify the column and bind the needle even inside a joined
        # or aliased subquery. Only the set-returning JSON primitive is vendor SQL.
        column, lhs_params = compiler.compile(self.source_expressions[0])
        value, rhs_params = compiler.compile(self.source_expressions[1])
        if connection.vendor == "postgresql":
            operator = "~" if self.match_case else "~*"
            sql = f"""SELECT 1 FROM jsonb_path_query({column}, 'strict $.**') AS j(val)
                      WHERE jsonb_typeof(j.val) IN ('string','number','boolean')
                        AND (j.val #>> '{{}}') {operator} {value}"""
        else:
            prefix = "" if self.match_case else "(?i)"
            sql = f"""SELECT 1 FROM json_tree({column}) j WHERE j.type NOT IN ('null','array','object')
                      AND (CASE j.type WHEN 'true' THEN 'true' WHEN 'false' THEN 'false'
                                ELSE CAST(j.atom AS TEXT) END) REGEXP ('{prefix}' || {value})"""
            if guard := json_substring_guard(column, lhs_params, (self.needle,), match_case=self.match_case):
                # The serialized text is only a necessary condition. Keys and
                # text spanning scalar boundaries must never prove a value hit.
                # Django compares this boolean expression to TRUE. Older
                # SQLite eagerly evaluates scalar AND, so require a lazy branch.
                return f"(CASE WHEN {guard[0]} THEN EXISTS ({sql}) ELSE 0 END)", (*guard[1], *lhs_params, *rhs_params)
        return f"EXISTS ({sql})", (*lhs_params, *rhs_params)


# Named file types are native search predicates. A collection view can request
# the same subset of each manifest without knowing which plugin saved a file.
FILETYPE_EXTENSIONS = {
    "video": CONSTANTS.VIDEO_FILE_EXTS,
    "audio": frozenset(
        {".mp3", ".m4a", ".aac", ".ogg", ".oga", ".opus", ".wav", ".flac", ".alac", ".aiff", ".wma", ".mka", ".ac3", ".eac3", ".dts"},
    ),
}


def article_results():
    from archivebox.plugins.discovery import get_snapshot_role_names
    from archivebox.plugins.output_groups import output_group_for_plugin

    providers = get_snapshot_role_names("article")
    if not providers:
        # Catalogs predating the article role expose the two readers as the
        # first two HTML replay providers in the Article text stack.
        providers = tuple(name for name in get_snapshot_role_names("html_replay") if output_group_for_plugin(name) == "article_text")[:2]

    # Article providers save the reader document and its plain text. A styled
    # HTML shell, embedded images or metadata can be large even for a login
    # prompt. Require 500 bytes of extracted text on the same successful row.
    results = ArchiveResult.objects.filter(plugin__in=providers, status=ArchiveResult.StatusChoices.SUCCEEDED)
    from archivebox.storage.models import ArchiveResultFile

    # Correlate both probes to this provider. An IN subquery over all
    # results can scan the entire archive for a single page of cards.
    links = ArchiveResultFile.objects.filter(archiveresult_id=OuterRef("pk"))
    linked = (
        Q(legacy_output_files={})
        & Exists(links.filter(path="content.html", file__size__gt=0))
        & Exists(links.filter(path="content.txt", file__size__gte=500))
    )
    legacy = ~Q(legacy_output_files={}) & Q(
        **{
            "legacy_output_files__content.html__size__gt": 0,
            "legacy_output_files__content.html__size__lte": sys.maxsize,
            "legacy_output_files__content.txt__size__gte": 500,
            "legacy_output_files__content.txt__size__lte": sys.maxsize,
        },
    )
    return results.filter(linked | legacy)


COLLECTION_FILETYPES = {"music", "podcast", "paper"}


def filter_output_plugins(results, filetype):
    """Scope both the search and the page projection to the actual producer."""
    if filetype not in COLLECTION_FILETYPES:
        return results
    results = results.filter(status=ArchiveResult.StatusChoices.SUCCEEDED)
    if filetype == "paper":
        # The PDF printer generates a copy of almost every HTML page.
        return results.exclude(plugin="pdf")
    if filetype == "music":
        return results.filter(plugin="ytdlp")
    return results.filter(plugin__in=("podcast_archiver", "ytdlp"))


# Use the same boundaries for page titles and filenames. A bare track
# number or "#" is common on albums, so require an explicit episode marker.
PODCAST_TITLE = r"(?:^|[^a-z])(?:podcasts?|(?:episode|ep)[ ._#-]*[0-9]+)(?:[^a-z]|$)"


def audio_source():
    # Size and duration overlap for live sets and spoken word. Explicit
    # provider routes win over ambiguous titles (including a song called
    # "Podcast"). Leave mixed playlists to the individual file names.
    spotify = r"^https?://open\.spotify\.com/(?:intl-[^/]+/)?(?:embed/)?"
    return Case(
        When(plugin="podcast_archiver", then=Value("podcast")),
        When(snapshot__url__iregex=spotify + "(track|album)/", then=Value("music")),
        When(snapshot__url__iregex=spotify + "(episode|show)/", then=Value("podcast")),
        When(
            Q(
                snapshot__url__iregex=(
                    r"^https?://([^.\/]+\.)*(blubrry\.com|libsyn\.com|simplecast(audio)?\.com|podbean\.com|podtrac\.com|megaphone\.fm|buzzsprout\.com|"
                    r"overcast\.fm|pca\.st|pocketcasts\.com|acast\.com|fireside\.fm|transistor\.fm|anchor\.fm|selfhosted\.show|thewaroncars\.org)/"
                ),
            )
            | Q(snapshot__url__iregex=r"(^|[./_-])(podcasts?|episodes?)([./_?-]|$)")
            | Q(snapshot__title__iregex=PODCAST_TITLE),
            then=Value("podcast"),
        ),
        default=Value(""),
    )


class MatchingOutputFiles(Func):
    """Test for matching output or return the matching manifest entries."""

    sql_cost = (1, 0, 0)

    def __init__(self, filetype: str, *, exists=False):
        self.filetype = filetype
        self.exists = exists
        expressions = [audio_source()] if filetype in ("music", "podcast") else []
        super().__init__("pk", "legacy_output_files", *expressions, output_field=BooleanField() if exists else JSONField())

    def as_sql(self, compiler, connection, function=None, template=None, arg_joiner=None, **extra_context):
        result, _ = compiler.compile(self.source_expressions[0])
        legacy, _ = compiler.compile(self.source_expressions[1])
        # Compile the same media predicate on both representations. CASE only
        # expands JSON for reports that still need to be converted.
        current, values = self._query(compiler, connection, result, None)
        old, params = self._query(compiler, connection, result, legacy)
        return f"CASE WHEN {legacy} = '{{}}' THEN {current} ELSE {old} END", (*values, *params)

    def _query(self, compiler, connection, result, legacy):
        from archivebox.storage.models import FileMap

        params = ()
        if legacy is None:
            entries = "storage_archiveresultfile link JOIN storage_file stored ON stored.id = link.file_id"
            scope = f"link.archiveresult_id = {result}"
            path, size, mime = "link.path", "stored.size", "stored.mimetype"
            aggregate = FileMap.aggregate(connection)
        elif connection.vendor == "postgresql":
            entries = f"jsonb_each(CASE WHEN jsonb_typeof({legacy}) = 'object' THEN {legacy} ELSE '{{}}'::jsonb END) f"
            scope = "jsonb_typeof(f.value) = 'object'"
            path, size, mime = "f.key", "f.value ->> 'size'", "f.value ->> 'mimetype'"
            aggregate = "jsonb_object_agg(f.key, f.value)"
        else:
            entries = f"json_each({legacy}) f"
            scope = "typeof(f.key) = 'text' AND f.type = 'object'"
            path, size, mime = "f.key", "json_extract(f.value, '$.size')", "json_extract(f.value, '$.mimetype')"
            aggregate = "json_group_object(f.key, json(f.value))"
        match = f"{path} ~* %s" if connection.vendor == "postgresql" else f"{path} REGEXP %s"
        # MIME types cover extensionless responses. Older captures may have
        # only filenames. Keep absent sizes distinct from known empty files.
        kind = {"music": "audio", "podcast": "audio", "paper": "pdf"}.get(self.filetype, self.filetype)
        extensions = FILETYPE_EXTENSIONS.get(kind, (f".{kind}",))
        mime_pattern = "application/pdf" if kind == "pdf" else f"{kind}/%"
        if connection.vendor == "postgresql":
            # Paths in response manifests can be very long. Only compare the
            # final extension, without running a regex over the whole path.
            suffix = f"(strpos({path}, '.') > 0 AND lower(split_part({path}, '.', -1)) = ANY(%s))"
            extensions_param: Any = sorted(ext[1:] for ext in extensions)
            params = (*params, mime_pattern, extensions_param)
        else:
            suffix = match
            pattern = "|".join(map(re.escape, sorted(extensions)))
            params = (*params, mime_pattern, rf"(?i)(?:{pattern})\Z")
        nonempty = f"COALESCE(CAST({size} AS TEXT), '1') <> '0'" if legacy else f"({size} IS NULL OR {size} > 0)"
        conditions = [scope, nonempty, f"(lower({mime}) LIKE %s OR {suffix})"]
        if self.filetype in COLLECTION_FILETYPES:
            conditions.append(f"COALESCE(lower({mime}), '') NOT LIKE 'text/%%'")
        if self.filetype in ("music", "podcast"):
            # A single playlist can contain both songs and episodes. Apply
            # the same classification per entry in search and rendering.
            source, source_params = compiler.compile(self.source_expressions[2])
            conditions.append(f"(CASE {source} WHEN 'podcast' THEN TRUE WHEN 'music' THEN FALSE ELSE {match} END) = %s")
            params += (*source_params, "(?i)" + PODCAST_TITLE, self.filetype == "podcast")
            if self.filetype == "music":
                # Test the audio bytes alone. The snapshot can include a large video.
                if legacy:
                    # Historical manifests can contain unknown or invalid sizes.
                    size = (
                        f"CASE WHEN {size} ~ '^[0-9]{{1,18}}$' THEN ({size})::bigint END"
                        if connection.vendor == "postgresql"
                        else f"CAST({size} AS INTEGER)"
                    )
                conditions.append(f"{size} > %s")
                params += (150_000,)
        select = "1" if self.exists else aggregate
        sql = f"""(SELECT {select} FROM {entries} WHERE {" AND ".join(conditions)})"""
        return ("EXISTS " + sql if self.exists else sql), params


class OutputPathExists(Func):
    """Read only names for this result, stopping at the first match."""

    def __init__(self, result, predicate):
        super().__init__(result, predicate, "legacy_output_files", output_field=BooleanField())

    sql_cost = (1, 0, 0)

    def as_sql(self, compiler, connection, function=None, template=None, arg_joiner=None, **extra_context):
        result, params = compiler.compile(self.source_expressions[0])
        predicate, values = compiler.compile(self.source_expressions[1])
        legacy, _ = compiler.compile(self.source_expressions[2])
        if connection.vendor == "postgresql":
            keys = f"jsonb_object_keys(CASE WHEN jsonb_typeof({legacy}) = 'object' THEN {legacy} ELSE '{{}}'::jsonb END)"
            entries = f"{keys} AS j(path)"
        else:
            entries = f"(SELECT key AS path FROM json_each({legacy})) AS j"
        return (
            f"CASE WHEN {legacy} = '{{}}' THEN EXISTS (SELECT 1 FROM storage_archiveresultfile j "
            f"WHERE j.archiveresult_id = {result} AND ({predicate})) "
            f"ELSE EXISTS (SELECT 1 FROM {entries} WHERE {predicate}) END",
            (*params, *values, *values),
        )


def reported_file_predicate(lookup, value, db):
    if lookup == "has_key":
        return OutputPathExists("pk", Exact(RawSQL("j.path", (), output_field=TextField()), Value(value)))
    if lookup == "exact" and connections[db].vendor == "sqlite":
        # json_group_object emits compact JSON. SQLite compares its text
        # directly, including whitespace, so compact the operand as well.
        value = Func(Value(value, output_field=JSONField()), function="json", output_field=JSONField())
    return Q(**{f"_file_map__{lookup}": value})


class PathContainsPairs(Func):
    def __init__(self, *expressions):
        super().__init__(*expressions, output_field=BooleanField())

    function = "archivebox_path_contains_pairs"

    def as_postgresql(self, compiler, connection, **extra_context):
        field, params = compiler.compile(self.source_expressions[0])
        mask = self.source_expressions[1]
        assert isinstance(mask, Value)
        bits = int.from_bytes(mask.value, "little")
        # PostgreSQL numbers bytea bits from the least significant bit.
        # Bound expression size for long pasted queries. Testing fewer pairs
        # only admits additional candidates to the exact substring check.
        positions = [i for i in range(bits.bit_length()) if bits & (1 << i)][:8]
        return "(" + " AND ".join(f"get_bit({field}, {i}) = 1" for i in positions) + ")", params * len(positions)


def recorded_path_contains(value):
    key = RawSQL("j.path", (), output_field=TextField())
    results = ArchiveResult.objects.filter(snapshot_id=OuterRef("pk"))
    if value.isascii() and (mask := ArchiveResult.path_pairs(value)):
        results = results.filter(
            Q(output_path_filter__isnull=True) | PathContainsPairs("output_path_filter", Value(mask.to_bytes(85, "little"))),
        )
    results = results.filter(OutputPathExists("pk", substring(key, value)))
    return Q(Exists(results))


def matching_tag_assignments(value, *, match_case=None):
    return tag_assignments_matching(substring("name", value, match_case=match_case))


class _CandidateRowPredicate(Func):
    """Use an equivalent point lookup when the paginator has already chosen snapshot IDs."""

    arity = 2

    def __init__(self, indexed, point, *, candidates=None, plugin_filter=None):
        super().__init__(indexed, point, output_field=BooleanField())
        self.candidates = candidates
        self.plugin_filter = plugin_filter

    def get_cost_expressions(self):
        # The two forms are alternatives, not cumulative work. Global scan
        # planning costs the indexed form; bounded verification uses the other.
        return self.source_expressions[:1]

    def as_sql(self, compiler, connection, function=None, template=None, arg_joiner=None, **extra_context):
        indexed, point = self.source_expressions
        return compiler.compile(point if getattr(compiler.query, "_archivebox_candidate_row", False) else indexed)


def snapshots_with_matching_tags(names):
    assignments = tag_assignments_matching(names)
    # Find snapshots by tag for the full query. When checking known snapshots,
    # seek their own assignments instead of materializing the entire matching set.
    return Q(
        _CandidateRowPredicate(
            Q(pk__in=assignments.values("snapshot_id")),
            Q(Exists(assignments.filter(snapshot_id=OuterRef("pk")))),
        ),
    )


def result_exists(results, db):
    if connections[db].vendor != "postgresql":
        return Q(Exists(results))
    # In an OR PostgreSQL can hash all matching results before reading
    # even the first snapshot. Keep the lookup on its snapshot_id index.
    # Coalesce preserves EXISTS semantics under negation when no row matches.
    hits = results.order_by().annotate(hit=Value(True))
    return Q(Coalesce(Subquery(hits.values("hit")[:1]), False))


def filetype_predicate(filetype, db):
    results = article_results() if filetype == "article" else filter_output_plugins(ArchiveResult.objects.all(), filetype)
    if filetype != "article":
        results = results.filter(MatchingOutputFiles(filetype, exists=True))
    postgres = connections[db].vendor == "postgresql"
    if postgres:
        results = results.order_by()
    point = result_exists(results.filter(snapshot_id=OuterRef("pk")), db)
    if not postgres or filetype not in ("music", "podcast"):
        return point

    # IN already ignores duplicate IDs. DISTINCT forces a full aggregation
    # even when a folder, domain or tag narrows this to a few snapshots.
    # A semi-join lets PostgreSQL choose either existing index.
    indexed = Q(pk__in=results.values("snapshot_id"))
    return Q(_CandidateRowPredicate(indexed, point))


def tags_predicate(term, *, exact=False):
    parts = term.items or term.value.split(",")
    if not all(parts):
        raise ValueError("Empty list item")
    match_case = has_uppercase(term.value)
    if exact:
        # The small index probe always starts from names. Expose the IN
        # directly so SQLite can seek the snapshot PK for each assignment.
        return reduce(and_, (Q(pk__in=tag_assignments_matching(Q(name=part)).values("snapshot_id")) for part in parts))
    predicates = (substring("name", part, match_case=match_case) for part in parts)
    return reduce(and_, (snapshots_with_matching_tags(predicate) for predicate in predicates))


def text_metadata(term, *, public):
    # These are positive witnesses for ordinary or quoted text. An absent
    # metadata match still leaves the configured index free to confirm the row.
    from archivebox.crawls.models import Crawl

    fields = ["title", "url", "timestamp"]
    crawl_fields = ["created_by__username"]
    if not public:
        fields.append("notes")
        crawl_fields.extend(("notes", "label"))
    # A shared crawl and its owner need one substring comparison per crawl,
    # not a join and repeated comparisons for every snapshot. Known candidates
    # use the same point-lookup alternative as tag and domain predicates.
    crawls = Crawl.objects.filter(reduce(or_, (substring(f, term.value) for f in crawl_fields))).order_by()
    crawl_match = Q(
        _CandidateRowPredicate(
            Q(crawl_id__in=crawls.values("pk")),
            Q(Exists(crawls.filter(pk=OuterRef("crawl_id")))),
        ),
    )
    tags = snapshots_with_matching_tags(substring("name", term.value))
    return reduce(or_, (substring(f, term.value) for f in fields)) | crawl_match | tags


def sql_leaf(term, db, *, rules=None, stack=(), public=False):
    f, v = term.field, term.value
    if "__" in f:
        # Advanced search uses the same field/lookup allowlist, type conversion
        # and relationship semantics as the manual Smart Folder builder.
        from archivebox.core.smart_folders import RuleQuery

        from archivebox.search.advanced import advanced_term, REGEX_LOOKUPS

        field, lookup = f.rsplit("__", 1)
        if public and (field not in PUBLIC_ADVANCED_FIELDS or lookup in REGEX_LOOKUPS):
            raise ValueError("This advanced field is available only in authenticated administrative searches.")
        return advanced_term(rules or RuleQuery(), field, lookup, v, stack, db)
    if f == "folder":
        from archivebox.core.smart_folders import RuleQuery

        return (rules or RuleQuery()).named_folders(v, stack, public=public)
    if f == "domain":
        return domain_substring(v, db)
    if f == "permissions":
        # Match the distinct stored values (normally three) then seek the
        # existing permissions index. LIMIT prevents SQLite from pushing the
        # regex down to every snapshot. Preserve partial terms and legacy case.
        pattern = ("" if has_uppercase(v) else "(?i)") + re.escape(v)
        if connections[db].vendor == "sqlite":
            matches = "SELECT permissions FROM (SELECT DISTINCT permissions FROM core_snapshot LIMIT -1) WHERE permissions REGEXP %s"
        else:
            matches = "SELECT permissions FROM (SELECT DISTINCT permissions FROM core_snapshot OFFSET 0) AS levels WHERE permissions ~ %s"
        return Q(permissions__in=RawSQL(matches, (pattern,)))
    if f in {"status", "title", "url"}:
        return substring(f, v)
    if f == "owner":
        from django.contrib.auth import get_user_model
        from archivebox.crawls.models import Crawl

        # Match each username once. Keep both joins inside SQL so an OR
        # with an unrelated term never forces every snapshot through them.
        users = get_user_model().objects.filter(substring("username", v)).order_by()
        crawls = Crawl.objects.filter(created_by_id__in=users.values("pk")).order_by()
        return Q(Exists(users)) & Q(crawl_id__in=crawls.values("pk"))
    if f in {"after", "before", "bookmarked"}:
        formats = {4: "%Y", 7: "%Y-%m", 10: "%Y-%m-%d"}
        if len(v) not in formats:
            raise ValueError("Use YYYY, YYYY-MM or YYYY-MM-DD")
        start = datetime.strptime(v, formats[len(v)]).replace(tzinfo=UTC)
        if f != "bookmarked":
            return Q(bookmarked_at__gte=start) if f == "after" else Q(bookmarked_at__lt=start)
        # The largest representable date has no exclusive upper bound.
        if start.year == 9999 and (len(v) == 4 or (start.month == 12 and (len(v) == 7 or start.day == 31))):
            return Q(bookmarked_at__gte=start)
        if len(v) == 4:
            stop = start.replace(year=start.year + 1)
        elif len(v) == 7:
            stop = (start + timedelta(days=31)).replace(day=1)
        else:
            stop = start + timedelta(days=1)
        return Q(bookmarked_at__gte=start, bookmarked_at__lt=stop)
    if f == "tags":
        return tags_predicate(term)
    if f in {"plugins", "filetype"}:
        parts = term.items or v.split(",")
        match_case = has_uppercase(v)
        if not all(parts):
            raise ValueError("Empty list item")
        results = ArchiveResult.objects.filter(snapshot_id=OuterRef("pk"))
        if f == "plugins":
            return reduce(
                and_,
                (result_exists(results.filter(substring("plugin", s, match_case=match_case), status="succeeded"), db) for s in parts),
            )
        grouped = Q()
        manifest_types = FILETYPE_EXTENSIONS.keys() | COLLECTION_FILETYPES | {"article"}
        for filetype in manifest_types & set(parts):
            grouped |= filetype_predicate(filetype, db)
        parts = [part for part in parts if part not in manifest_types]
        # Recorded paths include directories and compound filenames. Anchor
        # the match to the last extension so e.g. report.pdf.html is HTML.
        extensions = [part for part in parts if "." not in part and "/" not in part]
        if not extensions:
            return grouped | Q(pk__in=[])
        pattern = rf"\.[^./]*(?:{'|'.join(map(re.escape, extensions))})[^./]*\Z"
        lookup = Regex if match_case else IRegex
        path = RawSQL("j.path", (), output_field=TextField())
        keys = Q(lookup(path, Value(pattern)))
        if connections[db].vendor == "sqlite" and all(part.isascii() for part in extensions):
            # SQLite runs LIKE natively but calls Python for REGEXP. Most paths
            # lack the fragment altogether. Keep Unicode paths eligible for the
            # final comparison because LIKE only folds ASCII case. Non-ASCII
            # needles can also match ASCII paths, so they bypass this prefilter.
            path_hint = reduce(or_, (Q(IContains(path, part)) for part in extensions))
            unicode_path = Q(GreaterThan(Length(Cast(path, BinaryField())), Length(path)))
            keys = (path_hint | unicode_path) & keys
        return grouped | Q(Exists(results.filter(OutputPathExists("pk", keys))))
    if f == "meta":
        fields = (
            "url",
            "title",
            "timestamp",
            "notes",
            "status",
            "permissions",
            "bookmarked_at",
            "created_at",
            "modified_at",
            "downloaded_at",
            "fs_version",
            "depth",
            "num_uses_failed",
            "num_uses_succeeded",
            "retry_at",
            "delete_at",
            "output_size",
            "crawl_id",
            "parent_snapshot_id",
            "folder_id",
        )
        if public:
            fields = ("url", "title", "timestamp", "status", "permissions", "bookmarked_at", "created_at", "output_size")
        fields = (*fields, "pk")
        if connections[db].vendor == "sqlite" and re.search("[g-zG-Z]", v):
            from django.db.models import DateTimeField, IntegerField, UUIDField

            # Ordinary words can't occur in the textual representation of
            # integers or compact UUIDs. Avoid casting and case-folding each
            # of those values for every row. Retain ISO date separators.
            def possible(name):
                field = Snapshot._meta.pk if name == "pk" else Snapshot._meta.get_field(name)
                if field.is_relation:
                    field = getattr(field, "target_field")
                if isinstance(field, DateTimeField):
                    return not re.search("[a-su-yA-SU-Y]", v)
                return not isinstance(field, (IntegerField, UUIDField))

            fields = tuple(filter(possible, fields))
        base = reduce(or_, (substring(Cast(field, TextField()), v) for field in fields)) | snapshots_with_matching_tags(
            substring("name", v),
        )
        if public:
            return base
        from archivebox.crawls.models import Crawl

        # A single crawl can own thousands of snapshots with the same metadata.
        # Match its scalar config values and owner once, then test membership by
        # crawl ID while walking snapshots in the requested display order.
        crawl_fields = ("notes", "label", "created_by__username")
        crawl_matches = (
            reduce(or_, (substring(Cast(field, TextField()), v) for field in crawl_fields)),
            Q(ConfigContains("config", v)),
        )
        result = base | Q(ConfigContains("config", v))
        for predicate in crawl_matches:
            # Keep independent OR proofs visible to the common cost planner.
            # Hiding a scalar check and JSON traversal inside one IN subquery
            # makes the whole relation expensive, including cheap NOT rejection.
            crawls = Crawl.objects.filter(predicate).order_by()
            result |= Q(
                _CandidateRowPredicate(
                    Q(crawl_id__in=crawls.values("pk")),
                    Q(Exists(crawls.filter(pk=OuterRef("crawl_id")))),
                ),
            )
        return result
    return None
