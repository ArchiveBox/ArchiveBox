"""Machine filters shared by the Add preview and runner admission."""

import json
import re
from functools import lru_cache

from django.core.exceptions import EmptyResultSet, FieldError, ValidationError
from django.db.models import CharField, Exists, OuterRef, Q, TextField

from archivebox.machine.models import Machine, NetworkInterface
from django_abx_search.language import leaves
from archivebox.search.language import parse, sql_bounds


FIELDS = {prefix + field.name: field for prefix, model in (("", Machine), ("iface__", NetworkInterface)) for field in model._meta.fields}
# Preview reveals whether each machine matches. Staff can use Django lookups
# on machine and interface data without searching private config or related processes.
STAFF_FIELDS = {name: field for name, field in FIELDS.items() if not field.is_relation and name != "config"}


@lru_cache
def affinity_fields(*, can_override):
    operators, groups = [], {}
    for name, field in (FIELDS if can_override else STAFF_FIELDS).items():
        operators.append({"key": name, "description": str(field.verbose_name), "icon": "globe", "choices": []})
        groups.setdefault(tuple(field.get_lookups()), []).append(name)
    fields = [(names, {op: op for op in ops}) for ops, names in groups.items()]
    return {"affinity_operators": json.dumps(operators), "affinity_lookups": json.dumps({"fields": fields})}


def matching_machines(query, *, can_override, current=False):
    tree = parse(query, django=True)
    predicates = {}
    iface_id = None
    try:
        for term in leaves(tree):
            field, value = term.field, term.value
            if field in {"word", "literal"}:
                raise ValueError("Use field:value for machine filters.")

            if not can_override:
                path = field.removeprefix("iface__machine__")
                if not any(path == name or path.startswith(name + "__") for name in STAFF_FIELDS):
                    raise ValueError("Choose a machine or interface field.")

            if term.lookup:
                name, _, lookup = field.rpartition("__")
                if field in FIELDS:
                    name, lookup = field, "icontains"
                if isinstance(FIELDS.get(name), (CharField, TextField)):
                    field = f"{name}__{term.comparison(lookup)}"
            if field.endswith(("__in", "__range")):
                value = value.split(",")
                if field.endswith("__range") and len(value) != 2:
                    raise ValueError("A range needs two comma-separated values.")
            elif field.endswith("__isnull"):
                if value.lower() not in {"true", "false"}:
                    raise ValueError("Use true or false for isnull.")
                value = value.lower() == "true"
            elif field.endswith(("__regex", "__iregex")):
                re.compile(value)
            if field.startswith("iface__"):
                # Scope every predicate, including negation, to the same interface.
                # Joining all historical rows could admit a runner on a previous network.
                if iface_id is None:
                    if current:
                        iface_id = NetworkInterface.current(refresh=True).pk
                    else:
                        latest = NetworkInterface.objects.filter(machine_id=OuterRef("machine_id")).order_by("-modified_at", "-created_at")
                        iface_id = latest.values("pk")[:1]
                rows = NetworkInterface.objects.filter(machine_id=OuterRef("pk"), pk=iface_id).filter(
                    **{field.removeprefix("iface__"): value}
                )
                predicates[term] = Q(Exists(rows))
            else:
                predicates[term] = Q(**{field: value})
        predicate, _ = sql_bounds(tree, predicates)
        machines = Machine.objects.filter(predicate)
        if not current:
            # Compile without executing so malformed lookups fail even with no live runners.
            machines.query.sql_with_params()
        return machines
    except EmptyResultSet:
        return Machine.objects.none()
    except (FieldError, TypeError, ValidationError, OverflowError, re.error) as error:
        raise ValueError(str(error)) from error


def matches_current_machine(query):
    if query is None or query == "":
        return True
    if not isinstance(query, str):
        return False
    try:
        return matching_machines(query, can_override=True, current=True).filter(pk=Machine.current().pk).exists()
    except ValueError:
        # Config can also come from JSON imports. Never run a malformed pin anywhere.
        return False


def preview(query, *, can_override):
    from archivebox.crawls.base_algorithm import live_runner_machines

    machines = live_runner_machines()
    if query:
        machines = machines.filter(pk__in=matching_machines(query, can_override=can_override))
    return list(machines.order_by("hostname").values_list("hostname", flat=True))
