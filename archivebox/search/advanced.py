"""Django field lookups shared by Snapshot search, Smart Folders and Rules."""

import json
import re
from functools import lru_cache

import regex
from django.core.exceptions import ValidationError
from django.db import DataError, connections, models, transaction
from django.db.models import Exists, OuterRef, Q, Subquery, Value
from django.db.models.fields.json import KT
from django.db.models.functions import Cast, Coalesce
from django.db.models.lookups import Exact, IRegex, Regex

from archivebox.core.models import ArchiveResult, Snapshot
from django_rules_engine import RuleQuery as ModelQuery, clean_field_value
from django_abx_search.language import leaves, parse, sql_bounds, substring
from django_abx_search.language.search import SQLSearch
from django_smart_folders.models import NEGATIVE_LOOKUPS, OPERATORS
from archivebox.core.smart_folders import RuleQuery
from archivebox.machine.models import Process
from archivebox.plugins.discovery import get_plugin_catalog
from archivebox.search.language import PUBLIC_ADVANCED_FIELDS
from django_abx_search.pagination.prefetch import CandidateRowPredicate

REGEX_LOOKUPS = {"regex": "matches regular expression", "iregex": "matches regular expression ignoring case"}


@lru_cache(maxsize=1)
def regex_fields():
    # Process logs are searchable text. Never follow arbitrary relations from
    # Process into the machine or user, or expose process environment values.
    fields = dict(RuleQuery.model_fields())
    for field in Process._meta.concrete_fields:
        if isinstance(field, (models.CharField, models.TextField)):
            fields[f"archiveresult__process__{field.name}"] = (field, True)
    return {name: multi for name, (field, multi) in fields.items() if isinstance(field, (models.CharField, models.TextField))}


@lru_cache(maxsize=3)
def search_lookups(admin, *, catalog):
    """Share lookup sets and expand plugin paths only as the user types."""
    fields = {}
    for spec in RuleQuery.schema():
        if admin or spec["name"] in PUBLIC_ADVANCED_FIELDS:
            fields[spec["name"]] = tuple(spec["operators"])
    choices = {}
    fields["url_count"] = SQLSearch.count_lookups
    if admin:
        for name in regex_fields():
            fields[name] = (*fields.get(name, ()), *REGEX_LOOKUPS)
        if catalog:
            choices["plugins"] = {
                name: [hook.path.stem.lower() for hook in hooks]
                for name, plugin in sorted(get_plugin_catalog().items())
                if (hooks := plugin.filter_hooks("Snapshot"))
            }
        choices["statuses"] = ArchiveResult.StatusChoices.values
        choices["json"] = [name for name, (field, _) in RuleQuery.model_fields().items() if isinstance(field, models.JSONField)]
        choices["regex"] = REGEX_LOOKUPS
    grouped = {}
    for field, ops in fields.items():
        grouped.setdefault(ops, []).append(field)
    descriptions = OPERATORS | REGEX_LOOKUPS
    choices["fields"] = [(names, {op: descriptions[op] for op in ops}) for ops, names in grouped.items()]
    return json.dumps(choices, separators=(",", ":"))


def result_scope(field):
    # A real field or a JSON key takes priority over a plugin of the same name.
    if not field.startswith("archiveresult__") or field in RuleQuery.model_fields() or field in regex_fields():
        return field, {}
    _, plugin, *parts = field.split("__")
    if not parts or isinstance(RuleQuery.model_fields().get(f"archiveresult__{plugin}", (None,))[0], models.JSONField):
        return field, {}
    filters = {"plugin": plugin}
    if len(parts) >= 3 and parts[0].startswith("on_"):
        filters["hook_name__iexact"] = "__".join(parts[:2])
        parts = parts[2:]
    if parts[0] in ArchiveResult.StatusChoices.values:
        filters["status"] = parts.pop(0)
    return "archiveresult__" + "__".join(parts), filters


def result_predicate(filters, comparison, db, *, path=None):
    # SQLite can start from (status, snapshot) and PostgreSQL can bitmap
    # every success in the collection before intersecting it with the plugin
    # index. Filter status on the plugin matches in either case.
    results = ArchiveResult.objects.order_by()
    plugins = {k: v for k, v in filters.items() if k in {"plugin", "plugin__in"}}
    # Reuse the validated, typed comparison when combining alternatives.
    # A hook or a second status constraint must stay on its original result.
    plugin_filter = (filters["plugin"], path, comparison) if path and filters.keys() == {"plugin"} else None
    if plugins:
        if "status" in filters:
            results = results.filter(models.Case(models.When(status=filters.pop("status"), then=True), default=False))
        if path == "status":
            comparison = models.Case(models.When(comparison, then=True), default=False)
    results = results.filter(**filters).filter(comparison)
    # Listing all matches can start at the plugin index. Once a page, folder
    # or event has chosen candidates, probe (snapshot, plugin, hook_name)
    # instead of materializing the whole plugin's matching IDs for every row.
    matches = results.filter(snapshot_id=OuterRef("pk"))
    point = Q(Exists(matches))
    if connections[db].vendor == "postgresql":
        # Under OR PostgreSQL can hash the entire relation for EXISTS.
        hits = matches.order_by().annotate(hit=Value(True))
        point = Q(Coalesce(Subquery(hits.values("hit")[:1]), False))
    # Limit the input before evaluating any output data. A LIMIT on successful
    # matches could still read every file manifest in a sparse collection.
    candidates = ArchiveResult.objects.filter(**plugins).order_by().values("snapshot_id") if plugins else None
    return Q(CandidateRowPredicate(Q(pk__in=results.values("snapshot_id")), point, candidates=candidates, group=plugin_filter))


@lru_cache(maxsize=128)
def regex_term(field, lookup, text, db):
    # Reuse validated predicates across repeated events. OuterRef binds to
    # the current snapshot at execution time, never to a previous match.
    field, filters = result_scope(field)
    parent, _, key = field.rpartition("__")
    json_key = key and isinstance(RuleQuery.model_fields().get(parent, (None,))[0], models.JSONField)
    if json_key:
        multi = RuleQuery.model_fields()[parent][1]
    elif field in regex_fields():
        multi = regex_fields()[field]
    else:
        raise ValidationError("Choose a text field or a JSON key.")
    connection = connections[db]
    try:
        # The two databases use different regex dialects. Validate before
        # saving a search, even when there are no candidates to evaluate.
        if connection.vendor == "postgresql":
            with transaction.atomic(using=db), connection.cursor() as cursor:
                cursor.execute("SELECT '' ~ %s", [text])
        else:
            regex.compile(text)
    except (regex.error, OverflowError, DataError) as error:
        raise ValidationError(f"Invalid regular expression: {error}") from error

    result = field.startswith("archiveresult__")
    path = field.removeprefix("archiveresult__")
    column = Cast(KT(path), models.TextField()) if json_key else models.F(path)
    if connection.vendor == "sqlite":
        test = models.Func(
            column,
            Value(text),
            Value(lookup == "iregex"),
            function="archivebox_search_regex",
            output_field=models.BooleanField(),
        )
    else:
        test = (IRegex if lookup == "iregex" else Regex)(column, Value(text))
    # A regex can read an entire log. Schedule it behind scalar comparisons
    # and let the existing bounded SQL readers measure and adapt their windows.
    setattr(test, "sql_cost", (1, 0, 0))
    if result:
        return result_predicate(filters, test, db)
    if not multi:
        return Q(test)
    return Q(Exists(Snapshot.objects.filter(pk=OuterRef("pk")).filter(test)))


def advanced_term(rules, field, lookup, term, stack, db):
    text = term.value
    # A plugin's top-level output_json key can be searched directly, e.g.
    # headers__status:429. Keep real Snapshot fields and their lookups first.
    plugin, _, key = field.partition("__")
    if plugin not in RuleQuery.model_fields() and plugin in get_plugin_catalog():
        if not key:
            column = Cast(KT(f"output_json__{lookup}"), models.TextField())
            predicate = substring(column, term) if term.lookup else Exact(column, Value(text))
            return result_predicate({"plugin": plugin}, predicate, db)
        if lookup in REGEX_LOOKUPS and "__" not in key:
            field = f"archiveresult__{plugin}__output_json__{key}"
    if lookup in REGEX_LOOKUPS:
        return regex_term(field, lookup, text, db)
    field, filters = result_scope(field)
    spec = rules.specs.get(field)
    if not spec or lookup not in spec["operators"]:
        raise ValidationError("Choose a supported model field and comparison.")
    value = field_value(spec, lookup, text)
    # Validate the requested comparison before narrowing it. Related rows
    # still need the same EXISTS boundary, especially for negative matches.
    negative = lookup in NEGATIVE_LOOKUPS
    lookup = term.comparison(NEGATIVE_LOOKUPS.get(lookup, lookup), insensitive=field == "domain")
    if not filters and lookup not in {"startswith", "endswith"}:
        predicate = rules.compile_field(field, lookup, value, stack=stack)
        return ~predicate if negative else predicate

    # Scope and comparison must hold on one result, even when two hooks for
    # the same plugin have different statuses. Keep negation outside EXISTS
    # just like the unscoped multi-valued relationship in Smart Folders.
    model_field, multi = rules.fields[field]
    lookup, value = clean_field_value(model_field, spec, lookup, value)
    path = field.removeprefix("archiveresult__") if filters else field
    predicate = substring(path, term) if lookup in {"startswith", "endswith"} else Q(**{f"{path}__{lookup}": value})
    if filters:
        predicate = result_predicate(filters, predicate, db, path=path)
    elif multi:
        predicate = Q(Exists(Snapshot.objects.filter(pk=OuterRef("pk")).filter(predicate)))
    return ~predicate if negative else predicate


def field_value(spec, lookup, text):
    value = text
    try:
        if lookup in {"in", "not_in"}:
            # A JSON array preserves embedded commas, JSON types and relation IDs.
            value = json.loads(text) if text.startswith("[") else text.split(",")
        elif spec.get("type") == "json" and lookup in {"exact", "not_exact"}:
            value = json.loads(text)
        elif spec.get("units") and lookup not in {"isnull", "present"}:
            amount = re.fullmatch(r"([+-]?[0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]+)", text)
            if amount:
                value = {"amount": amount[1], "unit": amount[2]}
        elif spec.get("type") == "boolean" and text.lower() in {"true", "false"}:
            value = text.lower() == "true"
    except (ValueError, RecursionError) as error:
        raise ValidationError("Enter a valid JSON value for this comparison.") from error
    return value


@lru_cache(maxsize=1)
def result_fields():
    # The result itself is the search root. Restrict lookups to its columns,
    # so a rule cannot silently match a sibling result via the parent snapshot.
    return ModelQuery(ArchiveResult, [f.name for f in ArchiveResult._meta.concrete_fields])


def result_query(query):
    tree = parse(query, django=True)
    rules = result_fields()
    predicates = {}
    for term in leaves(tree):
        field, _, lookup = term.field.partition("__")
        spec = rules.specs.get(field)
        lookup = lookup or "exact"
        if not spec:
            raise ValidationError(f"Unknown ArchiveResult field: {field}")
        # JSON keys aren't model fields. Django's isnull on a key checks
        # whether it exists, unlike isnull on the whole JSON column.
        if lookup == "isnull" or (spec["type"] == "json" and lookup.endswith("__isnull")):
            if term.value.lower() not in {"true", "false"}:
                raise ValidationError("Use true or false for isnull.")
            predicates[term] = Q(**{term.field: term.value.lower() == "true"})
            continue
        if lookup not in spec["operators"]:
            raise ValidationError(f"Unsupported comparison for {field}: {lookup}")
        value = field_value(spec, lookup, term.value)
        if term.lookup and spec["type"] == "text" and (lookup in {"icontains", "not_contains"} or field == term.field):
            predicate = substring(field, term)
            predicates[term] = ~predicate if lookup == "not_contains" else predicate
        else:
            predicates[term] = rules.compile_field(field, lookup, value)
    return sql_bounds(tree, predicates)[0]
