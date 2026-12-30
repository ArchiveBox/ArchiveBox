"""Model-derived, parameterized snapshot predicates shared by folder views and exports."""

from functools import cached_property, lru_cache

import django_rule_query
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q, Exists, OuterRef, F, Value
from django.db.models.functions import Cast, Concat, MD5

CHILDREN_RULES = {"field": "folder", "lookup": "in_children", "value": "self"}
OPERATORS = {
    **django_rule_query.OPERATORS,
    "in_folder": "is in folder",
    "not_in_folder": "is not in folder",
    "in_children": "is in children of",
}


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


NEGATIVE_LOOKUPS = {**django_rule_query.NEGATIVE_LOOKUPS, "not_in_folder": "in_folder"}


class RuleQuery(django_rule_query.RuleQuery):
    @staticmethod
    def viewer_only(rules):
        return isinstance(rules, dict) and "viewer" in rules and not rules.keys() & {"query", "field", "op"}

    @staticmethod
    def viewer_query(rules, viewer=None):
        from archivebox.plugins.discovery import get_snapshot_list_views

        if viewer is None:
            viewer = rules.get("viewer") if isinstance(rules, dict) else None
        if not isinstance(viewer, str):
            return ""
        return get_snapshot_list_views().get(viewer, {}).get("query", "")

    @classmethod
    def filter_viewer(cls, queryset, rules, viewer=None):
        from archivebox.search.interpreter import sql_snapshot_search

        # Layer the viewer over the folder's own (possibly limited) selection.
        # Never splice it into the editable expression or its nested OR groups.
        query = cls.viewer_query(rules, viewer)
        if not query or query == rules.get("query") or cls.viewer_only(rules):
            return queryset
        filtered = sql_snapshot_search(queryset, query)
        return filtered if filtered is not None else queryset.none()

    def __init__(self, folders=None, *, validate=False, freeze_limits=False, scope=None):
        from archivebox.core.models import Snapshot

        self.model = Snapshot
        self.fields = model_fields()
        self.scope = scope
        self.uses_url_count = False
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
            from django_queryset_pagination.paginators import queryset_page

            # Reuse the bounded order-index probe for small playlists, avoiding
            # a full sort of a large folder before applying its limit.
            ids = queryset_page(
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

    def schema(self=None):
        # The CLI and admin read the schema before creating a query. Cache only
        # snapshot fields, never a RuleQuery and its request-specific scope.
        return RuleQuery._snapshot_schema()

    @staticmethod
    @lru_cache(maxsize=1)
    def _snapshot_schema():
        from archivebox.core.models import Snapshot

        result = [django_rule_query.field_spec(Snapshot, name, field) for name, (field, _) in model_fields().items() if name != "folder"]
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
        from django_search_query_language import literal_pattern

        by_id = {folder.pk: folder for folder in self.folders.values()}
        candidates = Folder.tree(public=True, folders=by_id.values()) if public else by_id.values()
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

    def compile(self, rules, stack=(), **context):
        # A viewer can be the only condition on a new folder. Never interpret
        # a missing plugin or an empty draft as a match for the whole library.
        if self.viewer_only(rules):
            if viewer_query := self.viewer_query(rules):
                return super().compile({"query": viewer_query}, stack=stack, **context)
            from archivebox.plugins.discovery import get_snapshot_list_views

            if isinstance(rules["viewer"], str) and rules["viewer"] not in get_snapshot_list_views():
                return Q(pk__in=[])
        return super().compile(rules, stack=stack, **context)

    def compile_node(self, node, build, depth, *, stack=(), **context):
        if "query" not in node:
            return super().compile_node(node, build, depth, stack=stack, **context)
        from archivebox.search.interpreter import SnapshotSearch

        try:
            if not isinstance(node["query"], str) or not node["query"].strip():
                raise ValueError("Enter a search expression.")
            # Stored builder conditions intersect the search, so matching
            # peers must also satisfy those conditions before grouping.
            scope = self.scope if self.scope is not None else self.model.objects.all()
            advanced = None
            if "field" in node or "op" in node:
                advanced = build({key: value for key, value in node.items() if key != "query"}, depth)
                scope = scope.filter(advanced)
            plan = SnapshotSearch(scope, node["query"], rules=self, stack=stack)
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
        if advanced is not None:
            query &= advanced
        return query

    def compile_field(self, name, lookup, value, *, stack=()):
        if name in PLUGIN_COUNTS:
            if isinstance(value, str) and value in PLUGIN_COUNTS:
                rhs = plugin_count(value)
            else:
                rhs = models.PositiveIntegerField().clean(value, None)
            lhs = plugin_count(name)
            comparison = lhs.get_lookup(lookup)
            if comparison is None:
                raise ValidationError("Choose a supported comparison.")
            return Q(comparison(lhs, rhs))
        if name not in {"folder", "domain", "tags__name"}:
            return super().compile_field(name, lookup, value)
        negative = lookup in NEGATIVE_LOOKUPS
        lookup = NEGATIVE_LOOKUPS.get(lookup, lookup)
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
            field, _ = self.fields.get(name, (models.CharField(), False))
            lookup, value = django_rule_query.clean_field_value(field, self.specs[name], lookup, value)
            if name == "domain":
                result = self.model.objects.domain_rule_q(lookup, value)
            elif name == "tags__name" and lookup != "isnull":
                from archivebox.search.language import snapshots_with_matching_tags

                # Match tag names once, then find snapshots by their link
                # IDs. Empty-tag checks still need the original outer join.
                result = snapshots_with_matching_tags(Q(**{f"name__{lookup}": value}))
            else:
                result = Q(Exists(self.model.objects.filter(pk=OuterRef("pk")).filter(**{f"{name}__{lookup}": value})))
        return ~result if negative else result
