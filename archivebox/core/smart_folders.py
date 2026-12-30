"""Model-derived, parameterized snapshot predicates shared by folder views and exports."""

from functools import lru_cache

import django_rule_query
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q, Exists, OuterRef
from django_smart_folders.models import (
    NEGATIVE_LOOKUPS,
    RuleQuery as FolderRuleQuery,
)

from archivebox.core.models import Folder, Snapshot
from archivebox.plugins.discovery import get_snapshot_list_views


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


class RuleQuery(FolderRuleQuery):
    model = Snapshot
    field_names = "__all__"
    field_options = {
        "exclude": {"reversed_domain"},
        "related_apps": {"core", "crawls"},
        "related_fields": {"auth.user": ("username",)},
        "max_depth": 2,
    }
    default_sort = "-created_at"
    viewers = staticmethod(get_snapshot_list_views)
    uses_url_count = False

    @classmethod
    def filter_query(cls, queryset, query):
        from archivebox.search.interpreter import sql_snapshot_search

        return sql_snapshot_search(queryset, query)

    def public_folders(self, folders):
        return Folder.tree(public=True, folders=folders)

    @classmethod
    @lru_cache
    def schema(cls):
        result = list(super().schema())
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
        result[1:1] = [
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

    def search_predicate(self, scope, query, stack):
        from archivebox.search.interpreter import SnapshotSearch

        plan = SnapshotSearch(scope, query, rules=self, stack=stack)
        if len(plan.sql) != len(plan.terms):
            # This same predicate drives folder deletion, bulk moves and rules,
            # sometimes inside a write transaction. Missing evidence from a bounded
            # backend scan must never be interpreted as a definitive non-match.
            raise ValidationError(
                "Saved folders require complete membership. Use database fields such as title:, tags: or meta: "
                "instead of full-text or link searches.",
            )
        return plan.complete_sql_predicate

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
        if name not in {"domain", "tags__name"}:
            return super().compile_field(name, lookup, value, stack=stack)
        negative = lookup in NEGATIVE_LOOKUPS
        lookup = NEGATIVE_LOOKUPS.get(lookup, lookup)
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
