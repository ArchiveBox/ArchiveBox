"""Install editable smart folders once for new and existing collections."""

from django.db import migrations
from django.utils import timezone


def create_default_folders(apps, schema_editor):
    alias = schema_editor.connection.alias
    Folder = apps.get_model("core", "Folder")
    folders = Folder.objects.using(alias)
    # All collections get the fixtures on upgrade, regardless of their contents.
    # Match by path and set defaults only on insert. Neither startup nor login
    # should undo an owner's later edits, reordering or deletions.
    folders.get_or_create(
        parent=None,
        name="⭐️ Favorites",
        defaults={"position": 1, "rules": {"field": "tags__name", "lookup": "icontains", "value": "⭐"}},
    )

    def group(name, position, children):
        container = {"field": "folder", "lookup": "in_children", "value": "self"}
        # A manual folder can own captures. Giving it children would change
        # its meaning, so follow the Inbox migration's naming convention.
        for label in (name, f"{name} (smart)"):
            parent, _ = folders.get_or_create(parent=None, name=label, defaults={"position": position, "rules": container})
            # Mirror Folder.is_container on the historical model. An extra
            # query changes membership, so never add children to that rule.
            if parent.rules and {k: v for k, v in parent.rules.items() if k not in {"limit", "sort", "viewer"}} == container:
                break
        else:
            return
        # Years is one dated set, not a rolling calendar. If 0069 seeded it
        # last year, 0070 must not append a sixth year or undo later edits.
        if name == "Years" and folders.filter(parent=parent).exists():
            return
        existing = set(folders.filter(parent=parent, name__in=[label for label, _ in children]).values_list("name", flat=True))
        folders.bulk_create(
            [
                Folder(parent=parent, position=i, name=label, rules=rules)
                for i, (label, rules) in enumerate(children)
                if label not in existing
            ],
        )

    # Individual plugins seed their children after the container exists.
    group("🗂️ Media Types", 2, [])

    def size(lookup, amount, unit="MB"):
        return {"field": "output_size", "lookup": lookup, "value": {"amount": amount, "unit": unit}}

    # These are overlapping thresholds. Only the 250 MB view stops at 1 GB.
    group(
        "Sizes",
        3,
        [
            (">1GB", size("gte", "1", "GB")),
            (">250mb", {"op": "AND", "sort": "output_size", "rules": [size("gte", "250"), size("lt", "1", "GB")]}),
            (">50mb", size("gte", "50")),
            (">20mb", size("gte", "20")),
            ("<1mb", size("lt", "1")),
        ],
    )
    year = timezone.now().year
    group("Years", 4, [(str(y), {"query": f"bookmarked:{y}"}) for y in range(year, year - 5, -1)])

    if schema_editor.connection.vendor == "sqlite":
        # Only Folder rows can acquire new foreign keys. A collection-wide
        # check would scan every capture and result while holding the writer.
        schema_editor.connection.check_constraints(table_names=[Folder._meta.db_table])
        schema_editor.checked_foreign_keys = True


class Migration(migrations.Migration):
    dependencies = [("core", "0068_repair_snapshot_tag_id")]
    # Removing the defaults on reversal could destroy a user's edited folders.
    operations = [migrations.RunPython(create_default_folders, migrations.RunPython.noop)]
