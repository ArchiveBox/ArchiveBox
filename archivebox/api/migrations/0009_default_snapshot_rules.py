"""Install editable rules once in new and existing collections."""

from django.db import migrations


def create_rules(apps, schema_editor):
    db = schema_editor.connection.alias
    rules = apps.get_model("api", "Rule").objects.using(db)
    tags = apps.get_model("core", "Tag").objects.using(db)

    def create(name, signal, actions, **scope):
        # A collection may already have an owner's rule with this name.
        # Never replace its actions, scope or enabled setting.
        rules.get_or_create(
            name=name,
            defaults=dict(ref="archivebox.core.models.Snapshot", signal=signal, enabled=True, actions=actions, **scope),
        )

    create(
        "🛑 Stalled-snapshot-cleanup",
        "UPDATE",
        [{"type": "seal_snapshot"}, {"type": "add_tags", "add_tags": "stalled"}],
        query="status:started",
        inactive_days=2,
    )
    # A few unavailable formats can coexist with many useful outputs.
    # Count distinct plugins and exclude retries to keep failures bounded.
    create(
        "↻ Auto-retry-failed-snapshots",
        "CAPTURE_COMPLETED",
        [{"type": "new_crawl", "tags": "retry"}],
        query=(
            "~tags__name__exact:retry AND (\n"
            "  tags__name__exact:stalled OR\n"
            "  (failed_plugins__gte:4 AND failed_plugins__gte:saved_plugins) OR\n"
            "  (failed_plugins__gt:0 AND saved_plugins__exact:0)\n)"
        ),
        inactive_days=4,
    )
    tag = tags.filter(name__iexact="depth=1").first() or tags.create(name="depth=1")
    create(
        "🏷️ Set-depth-via-tags",
        "TAGGED",
        [{"type": "new_crawl", "max_depth": 1, "only_new": True}],
        relationship=str(tag.pk),
    )


class Migration(migrations.Migration):
    dependencies = [("api", "0008_rule_search")]
    operations = [migrations.RunPython(create_rules, migrations.RunPython.noop)]
