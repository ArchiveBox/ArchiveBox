"""Model-derived, parameterized snapshot predicates shared by folder views and exports."""

import json
import re
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from functools import cached_property, lru_cache

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q, Exists, OuterRef, F, Value
from django.db.models.functions import Cast, Concat, MD5
from django.utils import timezone

CHILDREN_RULES = {"field": "folder", "lookup": "in_children", "value": "self"}
OPERATORS = {
    "exact": "is",
    "not_exact": "is not",
    "icontains": "contains",
    "not_contains": "does not contain",
    "istartswith": "starts with",
    "iendswith": "ends with",
    "in": "is one of",
    "not_in": "is not one of",
    "gt": "is greater than",
    "gte": "is at least",
    "lt": "is less than",
    "lte": "is at most",
    "isnull": "is empty",
    "present": "is present",
    "past_days": "in the last days",
    "has_key": "has key",
    "in_folder": "is in folder",
    "not_in_folder": "is not in folder",
    "in_children": "is in children of",
}
UNITS = {"B": 1, "KB": 1000, "MB": 1000**2, "GB": 1000**3, "TB": 1000**4, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3}


@lru_cache(maxsize=1)
def model_fields():
    from archivebox.core.models import Snapshot

    fields = {}

    def visit(model, prefix="", multi=False, ancestors=()):
        for field in model._meta.get_fields():
            if field.hidden or field.name.startswith("_") or field.name == "reversed_domain":
                continue
            path = prefix + field.name
            if field.is_relation:
                related = field.related_model
                if not related or related in ancestors or related is Snapshot:
                    continue
                many = multi or field.one_to_many or field.many_to_many
                fields[path] = (related._meta.pk, many)
                if len(ancestors) < 2 and related._meta.app_label in {"core", "crawls"}:
                    visit(related, path + "__", many, (*ancestors, model))
                elif related._meta.label_lower == "auth.user":
                    fields[path + "__username"] = (related._meta.get_field("username"), many)
            elif not isinstance(field, models.BinaryField):
                fields[path] = (getattr(field, "output_field", field), multi)

    visit(Snapshot)
    return fields


def field_spec(name, field):
    from archivebox.core.models import Snapshot

    model, labels = Snapshot, []
    for part in name.split("__"):
        descriptor = model._meta.get_field(part)
        if descriptor.is_relation:
            model = descriptor.related_model
            label = model._meta.verbose_name_plural if descriptor.one_to_many or descriptor.many_to_many else model._meta.verbose_name
        else:
            label = descriptor.verbose_name
        labels.append(str(label).capitalize())
    if isinstance(field, models.BooleanField):
        kind, lookups = "boolean", ["exact", "not_exact", "isnull", "present"]
    elif isinstance(field, (models.IntegerField, models.FloatField, models.DecimalField)):
        kind, lookups = "number", ["exact", "not_exact", "gt", "gte", "lt", "lte", "in", "not_in", "isnull", "present"]
    elif isinstance(field, (models.DateField, models.TimeField)):
        kind, lookups = "date", ["exact", "gt", "gte", "lt", "lte", "past_days", "isnull", "present"]
    elif isinstance(field, models.JSONField):
        kind, lookups = "json", ["exact", "not_exact", "has_key", "isnull", "present"]
    else:
        kind, lookups = (
            "text",
            ["exact", "not_exact", "icontains", "not_contains", "istartswith", "iendswith", "in", "not_in", "isnull", "present"],
        )
    return {
        "name": name,
        "label": " → ".join(labels),
        "type": kind,
        "operators": lookups,
        "choices": list(field.flatchoices) if field.choices else [],
        "related_model": descriptor.related_model._meta.label_lower if descriptor.is_relation else None,
        "units": list(UNITS) if kind == "number" and ("bytes" in str(field.help_text).lower() or name.endswith("_size")) else [],
    }


# Count plugins, not attempts. A hook can report multiple results and a
# successful metadata-only operation need not have saved any output.
PLUGIN_COUNTS = {
    "failed_plugins": Q(status="failed"),
    "saved_plugins": Q(status="succeeded", output_size__gt=0),
}


def plugin_count(name):
    from django.db.models.functions import Coalesce
    from archivebox.core.models import ArchiveResult

    counts = (
        ArchiveResult.objects.filter(PLUGIN_COUNTS[name], snapshot_id=OuterRef("pk"))
        .order_by()
        .values("snapshot_id")
        .annotate(total=models.Count("plugin", distinct=True))
    )
    return Coalesce(models.Subquery(counts.values("total")), 0)


# Match page headings, not articles that mention a WAF, CAPTCHA or HTTP code.
# Some challenges (including Akamai denials and OpenReview) return HTTP 200.
BLOCKED_TITLE = (
    r"^\s*(?:just a moment|attention required!?\s*\|\s*cloudflare|vercel security checkpoint|"
    r"checking your (?:browser(?: before accessing)?|connection)|verifying your browser|human verification|security check|"
    r"making sure you['’]re not a bot|are you a human\??|are you human\??|bot verification|"
    r"you have been blocked|sorry, you have been blocked|the request could not be satisfied|"
    r"incapsula incident id(?:: [0-9-]+)?|sucuri website firewall|datadome captcha|captcha delivery|"
    r"security check required|aws waf captcha|captcha required|please complete the security check|"
    r"please enable (?:js|javascript) and disable any ad blocker|enable javascript and cookies to continue|"
    r"(?:please )?verify (?:that )?you(?:'re| are) (?:a )?(?:human|real user)|let['’]s confirm you are human|"
    r"(?:bloomberg - )?are you a robot\??|captcha (?:check|challenge)|robot check|pardon our interruption|"
    r"access (?:denied|blocked)|access to this page has been denied|request (?:blocked|rejected)|blocked|"
    r"forbidden|too many requests|service unavailable|bad gateway|gateway time-?out|internal server error|"
    r"(?:page |site |post |file )?not found|page (?:unavailable|not available)|error: doi not found|"
    r"error (?:400 \(bad request\)|404 \(not found\))!!1?|"
    r"(?:error )?[45][0-9]{2}(?::? (?:page not found|not found|forbidden|access denied|too many requests|internal server error))?|"
    r"log ?in|log into facebook|log in or sign up to view|sign in(?: to (?:continue|cern|your account))?|"
    r"sign in or create an account|authentication required|login required)"
    r"[.…!]*(?:\s*$|\s+[|•・·–—-]\s+)"
)
# Only match path segments in the settled URL. The initial request, an OAuth
# round trip, and a return URL in the query string are not landing pages.
AUTH_URL = r"https?://[^?#\s]+/(?:log[-_]?in|sign[-_]?in|signing|auth|authenticate|oauth2?|sso)(?:[/;?#\s]|$)"


def blocked_snapshots() -> Q:
    from archivebox.core.models import ArchiveResult

    results = ArchiveResult.objects.filter(snapshot_id=OuterRef("pk"))
    # A saved bookmark title can outlive a shorter rendered title. Prefer the
    # title hook's final result, including when a challenge has cleared.
    titles = results.filter(plugin="title", status="succeeded").exclude(output_str="")

    # Only the navigation hook reports the main document. Other plugins can
    # fail on assets or third-party services even for a successful capture.
    # Retries update the unique (snapshot, plugin, hook_name) row in place.
    navigation = results.filter(plugin="chrome", hook_name="on_Snapshot__30_chrome_navigate")
    error = navigation.filter(status="failed").filter(
        Q(output_str__regex=r"^HTTP [45][0-9]{2}(:| |$)")
        | Q(output_str__contains="net::ERR_HTTP_RESPONSE_CODE_FAILURE")
        | Q(output_json__status__gte=400, output_json__status__lt=600),
    )
    # Chrome records the settled URL on the Page loaded line. Ignore progress
    # messages about earlier attempts and the CAPTCHA solver's success count.
    loaded = navigation.filter(status="succeeded")
    login = loaded.filter(process__stdout__iregex=rf"(?:^|\n)Page loaded: {AUTH_URL}")
    challenge = loaded.filter(output_str__endswith="(Cloudflare challenge unsolved)")
    return (
        Q(Exists(error))
        | Q(Exists(titles.filter(output_str__iregex=BLOCKED_TITLE)))
        | (~Q(Exists(titles)) & (Q(title__iregex=BLOCKED_TITLE) | Q(Exists(challenge))))
        | (~Q(url__iregex="^" + AUTH_URL) & Q(Exists(login)))
    )


class RuleQuery:
    def __init__(self, folders=None, *, validate=False, freeze_limits=False):
        self._folders = folders
        self.validate = validate
        self.freeze_limits = freeze_limits
        self.cache = {}
        self.specs = {spec["name"]: spec for spec in self.schema()}

    @cached_property
    def folders(self):
        # Most event searches use only snapshot fields. Load the tree
        # only if a condition actually references folder membership.
        from archivebox.core.models import Folder

        return {str(f.pk): f for f in (self._folders if self._folders is not None else Folder.objects.all())}

    @cached_property
    def children(self):
        children = {}
        for folder in self.folders.values():
            children.setdefault(str(folder.parent_id), []).append(folder)
        return children

    @staticmethod
    @lru_cache(maxsize=1)
    def sort_fields():
        from archivebox.core.models import Snapshot

        return {
            field.name: str(field.verbose_name).capitalize()
            for field in Snapshot._meta.concrete_fields
            if not field.is_relation and not isinstance(field, (models.JSONField, models.BinaryField))
        }

    @classmethod
    def ordering(cls, folder):
        from archivebox.core.models import Snapshot

        sort = (folder.rules or {}).get("sort", "-created_at")
        if sort == "?":
            # Stable shuffle: pagination, exports and bulk moves see the same set.
            return [MD5(Concat(Cast("pk", models.CharField()), Value(str(folder.pk)))).asc(), "pk"]
        if not isinstance(sort, str) or sort.removeprefix("-") not in cls.sort_fields():
            raise ValidationError("Choose a supported sort field.")
        field, descending = sort.removeprefix("-"), sort.startswith("-")
        order = sort
        if Snapshot._meta.get_field(field).null:
            order = F(field).desc(nulls_last=True) if descending else F(field).asc(nulls_last=True)
        return [order, "-pk" if descending else "pk"]

    def limit(self, folder, query):
        from archivebox.core.models import Snapshot

        ordering = self.ordering(folder)
        limit = folder.rules.get("limit")
        if limit is None:
            return query
        if type(limit) is not int or not 1 <= limit <= 2**63 - 1:
            raise ValidationError("Limit must be a positive whole number, or blank.")
        if self.validate:
            return query
        matches = Snapshot.objects.filter(query).order_by(*ordering)
        if not self.freeze_limits:
            # Keep the saved sort and limit inside the membership subquery.
            # Otherwise each page, count and nested rule binds the whole
            # playlist again before applying the user's filters and sort.
            return Q(pk__in=matches.values("pk")[:limit])
        if limit <= 1000:
            from archivebox.misc.paginators import snapshot_page

            # Reuse the bounded order-index probe for small playlists, avoiding
            # a full sort of a large folder before applying its limit.
            ids = snapshot_page(
                matches.values_list("pk", flat=True),
                base_queryset=Snapshot.objects.values_list("pk", flat=True),
                start=0,
                size=limit,
            )
            return Q(pk__in=ids)
        # Freeze a scalar boundary before writes so a limited folder cannot
        # refill and move more than the initially selected set. No ID list/lock.
        first = ordering[0]
        expression = F(first.lstrip("-")) if isinstance(first, str) else first.expression
        descending = first.startswith("-") if isinstance(first, str) else first.descending
        matches = matches.alias(_folder_order=expression)
        boundary = list(matches.annotate(_value=expression).values_list("_value", "pk")[limit - 1 : limit])
        if not boundary:
            return query
        value, pk = boundary[0]
        comparison = "gte" if descending else "lte"
        cutoff = Q(_folder_order=value, **{f"pk__{comparison}": pk})
        cutoff |= Q(_folder_order__isnull=False) if value is None else Q(**{f"_folder_order__{'gt' if descending else 'lt'}": value})
        return Q(pk__in=matches.filter(cutoff).order_by().values("pk"))

    @staticmethod
    @lru_cache(maxsize=1)
    def schema():
        result = [field_spec(name, field) for name, (field, _) in model_fields().items() if name != "folder"]
        for name in PLUGIN_COUNTS:
            result.append(
                dict(
                    name=name,
                    label=name.replace("_", " ").capitalize(),
                    type="number",
                    operators=["exact", "gt", "gte", "lt", "lte"],
                    choices=[],
                    units=[],
                ),
            )
        result[:0] = [
            {
                "name": "folder",
                "label": "Folder",
                "type": "folder",
                "operators": ["in_folder", "not_in_folder", "in_children"],
                "choices": [],
                "units": [],
            },
            {
                "name": "domain",
                "label": "Domain",
                "type": "text",
                "operators": ["exact", "not_exact", "icontains", "not_contains", "istartswith", "iendswith", "in", "not_in"],
                "choices": [],
                "units": [],
            },
        ]
        result.append(dict(name="blocked", label="Blocked", type="boolean", operators=["exact", "not_exact"], choices=[], units=[]))
        return result

    def folder(self, folder_id, stack=()):
        key = str(folder_id)
        if len(stack) > 64:
            raise ValidationError("Use at most 64 levels of folder references.")
        if key in stack:
            raise ValidationError("Smart folder rules cannot contain a cycle.")
        if key in self.cache:
            return self.cache[key]
        folder = self.folders.get(key)
        if folder is None:
            return Q(pk__in=[])
        children = self.children.get(key, ())
        if folder.is_smart:
            query = self.compile(folder.rules, (*stack, key))
        else:
            query = Q(folder_id=folder.pk)
        # Validate the future union before nesting a folder. Its old membership
        # remains readable while the independently committed move is in progress.
        if children and not folder.is_container:
            for child in children:
                query |= self.folder(child.pk, (*stack, key))
        if folder.is_smart:
            query = self.limit(folder, query)
        self.cache[key] = query
        return query

    def named_folders(self, value, stack, *, public=False):
        from archivebox.core.models import Folder
        from archivebox.search.language import literal_pattern

        by_id = {folder.pk: folder for folder in self.folders.values()}
        candidates = Folder.tree(public=True) if public else by_id.values()
        pattern = literal_pattern(value)
        result = Q(pk__in=[])
        for folder in candidates:
            # An ancestor in a breadcrumb is not an extra match. A parent's
            # rules and limit determine which descendants belong to that folder.
            matches = str(folder.pk) == value or pattern.search(folder.name)
            if not matches and " / " in value:
                label = " / ".join(folder.path_parts(by_id))
                matches = any(match.end() > len(label) - len(folder.name) for match in pattern.finditer(label))
            if matches:
                result |= self.folder(folder.pk, stack)
        return result

    def advanced_term(self, field, lookup, text, stack):
        """Decode the builder's typed values, then apply its existing allowlist and cleaning."""
        spec = self.specs.get(field, {})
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
        return self.compile({"field": field, "lookup": lookup, "value": value}, stack)

    def compile(self, rules, stack=()):
        from archivebox.core.models import Snapshot

        count = 0

        def build(node, depth=0):
            nonlocal count
            count += 1
            if count > 100 or depth > 8 or not isinstance(node, dict):
                raise ValidationError("Use at most 100 rules and 8 nested groups.")
            if "query" in node:
                from archivebox.search.interpreter import SnapshotSearch

                try:
                    if not isinstance(node["query"], str) or not node["query"].strip():
                        raise ValueError("Enter a search expression.")
                    plan = SnapshotSearch(Snapshot.objects.all(), node["query"], rules=self, stack=stack)
                except (ValueError, OverflowError, RecursionError) as error:
                    raise ValidationError(str(error)) from error
                if len(plan.sql) != len(plan.terms):
                    # This same predicate drives folder deletion, bulk moves and rules,
                    # sometimes inside a write transaction. Missing evidence from a bounded
                    # backend scan must never be interpreted as a definitive non-match.
                    raise ValidationError(
                        "Saved folders require complete membership. Use database fields such as title:, tags: or meta: "
                        "instead of full-text or link searches.",
                    )
                query = plan.complete_sql_predicate
                # Historical rule trees stay in their typed, lossless representation.
                # Adding search intersects the entire tree, including a negated root.
                if "field" in node or "op" in node:
                    advanced = {key: value for key, value in node.items() if key != "query"}
                    query &= build(advanced, depth)
                return query
            if "op" in node:
                op, children = node.get("op"), node.get("rules")
                if (
                    op not in {"AND", "OR", "NOT"}
                    or not isinstance(children, list)
                    or not 1 <= len(children) <= 2
                    or (op == "NOT" and len(children) != 1)
                ):
                    raise ValidationError("AND/OR groups take one or two members; NOT takes one group or condition.")
                parts = [build(child, depth + 1) for child in children]
                result = parts[0]
                for part in parts[1:]:
                    result = result & part if op == "AND" else result | part
                if op == "NOT":
                    # SQLite can seek IS NULL, but NOT (column IS NOT NULL)
                    # scans the index. Keep simple null predicates sargable.
                    if len(result.children) == 1 and isinstance(result.children[0], tuple) and result.children[0][0].endswith("__isnull"):
                        name, value = result.children[0]
                        return Q(**{name: not value})
                    return ~result
                return result
            name, lookup, value = node.get("field"), node.get("lookup"), node.get("value")
            spec = self.specs.get(name)
            if not spec or lookup not in spec["operators"]:
                raise ValidationError("Choose a supported model field and comparison.")
            if name == "blocked":
                expected = models.BooleanField().clean(value, None)
                blocked = blocked_snapshots()
                return blocked if expected == (lookup == "exact") else ~blocked
            if name in PLUGIN_COUNTS:
                if isinstance(value, str) and value in PLUGIN_COUNTS:
                    rhs = plugin_count(value)
                else:
                    rhs = models.PositiveIntegerField().clean(value, None)
                lhs = plugin_count(name)
                return Q(lhs.get_lookup(lookup)(lhs, rhs))
            negative = lookup in {"not_exact", "not_contains", "not_in", "not_in_folder"}
            lookup = {"not_exact": "exact", "not_contains": "icontains", "not_in": "in", "not_in_folder": "in_folder"}.get(lookup, lookup)
            if name == "folder":
                if lookup == "in_children":
                    parent = stack[-1] if value == "self" and stack else str(value)
                    if parent not in self.folders and self.validate:
                        raise ValidationError("Choose an existing parent folder.")
                    result = Q(pk__in=[])
                    physical, pending, visited = [], [parent], set()
                    while pending:
                        key = pending.pop()
                        if key in visited:
                            raise ValidationError("Folders cannot contain a cycle.")
                        visited.add(key)
                        # Include any remaining source rows during a partial move.
                        children = self.children.get(key, ())
                        if key in self.folders and (self.folders[key].is_container or children):
                            physical.append(key)
                        for child in children:
                            if child.is_container and not child.rules.get("limit"):
                                pending.append(str(child.pk))
                            elif child.is_smart:
                                result |= self.folder(child.pk, stack)
                            else:
                                physical.append(str(child.pk))
                    result |= Q(folder_id__in=physical)
                else:
                    if value != "*" and str(value) not in self.folders and self.validate:
                        raise ValidationError("Choose an existing folder or ANY.")
                    if value == "*":
                        result, negative = Q(folder__isnull=negative), False
                    else:
                        result = self.folder(value, stack)
            else:
                field, multi = model_fields().get(name, (models.CharField(), False))
                if lookup in {"isnull", "present"}:
                    value, lookup = lookup == "isnull", "isnull"
                elif lookup == "past_days":
                    try:
                        days = int(value)
                        if not 0 <= days <= 365000:
                            raise ValueError
                        value = timezone.now() - timedelta(days=days)
                        if not isinstance(field, models.DateTimeField):
                            value = value.date()
                        lookup = "gte"
                    except (ValueError, TypeError, OverflowError) as error:
                        raise ValidationError("Enter a valid number of days.") from error
                else:
                    values = value if lookup == "in" else [value]
                    if not isinstance(values, list) or not values or len(values) > 100:
                        raise ValidationError("Enter between 1 and 100 values.")
                    cleaned = []
                    for item in values:
                        try:
                            if isinstance(item, dict) and spec["units"]:
                                amount = Decimal(str(item["amount"])) * UNITS[item["unit"]]
                                if not amount.is_finite() or amount != amount.to_integral_value():
                                    raise ValueError
                                item = int(amount)
                            if lookup != "has_key":
                                item = field.clean(item, None)
                                if (
                                    isinstance(field, models.DateTimeField)
                                    and item is not None
                                    and settings.USE_TZ
                                    and timezone.is_naive(item)
                                ):
                                    item = timezone.make_aware(item, timezone.get_default_timezone())
                            if lookup in {"icontains", "istartswith", "iendswith"} and not item:
                                raise ValueError
                            cleaned.append(item)
                        except (ValueError, TypeError, KeyError, InvalidOperation, OverflowError) as error:
                            raise ValidationError("Enter a valid value for this field.") from error
                    value = cleaned if lookup == "in" else cleaned[0]
                if name == "domain":
                    result = Snapshot.objects.domain_rule_q(lookup, value)
                elif name == "tags__name" and lookup != "isnull":
                    from archivebox.core.tag_util import tag_assignments_matching

                    # Match tag names once, then find snapshots by their link
                    # IDs. Empty-tag checks still need the original outer join.
                    assignments = tag_assignments_matching(Q(**{f"name__{lookup}": value}))
                    result = Q(pk__in=assignments.values("snapshot_id"))
                elif multi:
                    result = Q(Exists(Snapshot.objects.filter(pk=OuterRef("pk")).filter(**{f"{name}__{lookup}": value})))
                else:
                    result = Q(**{f"{name}__{lookup}": value})
            return ~result if negative else result

        return build(rules)
