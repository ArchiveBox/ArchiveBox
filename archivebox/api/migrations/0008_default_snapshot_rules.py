"""Install editable rules once in new and existing collections."""

from uuid import NAMESPACE_URL, uuid5

from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError


def create_rules(apps, schema_editor, *, reverse=False):
    db = schema_editor.connection.alias
    rules = apps.get_model("api", "Rule").objects.using(db)
    tags = apps.get_model("core", "Tag").objects.using(db)

    def create(name, signal, actions, **scope):
        # An owner can already have a rule of the same name. A stable ID
        # distinguishes our fixtures from theirs when reversing the migration.
        pk = uuid5(NAMESPACE_URL, f"https://archivebox.io/admin/rules/{name}")
        defaults = (
            dict(
                ref="archivebox.core.models.Snapshot",
                signal=signal,
                enabled=True,
                actions=actions,
                query="",
                inactive_days=0,
                relationship="",
            )
            | scope
        )
        if reverse:
            # The old webhook schema requires unique (ref, endpoint). Three
            # action-only fixtures cannot all survive with an empty endpoint.
            rules.filter(
                pk=pk,
                name=name,
                num_uses_succeeded=0,
                num_uses_failed=0,
                position=0,
                stop_processing=False,
                stop_on_failure=True,
                endpoint="",
                matched_snapshots__isnull=True,
                keep_last_response=False,
                **defaults,
            ).delete()
        elif not rules.filter(pk=pk).exists():
            rules.get_or_create(name=name, defaults={"pk": pk, **defaults})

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
    tag = tags.filter(name__iexact="depth=1").first()
    if tag is None:
        if reverse:
            return
        tag = tags.create(name="depth=1")
    create(
        "🏷️ Set-depth-via-tags",
        "TAGGED",
        [{"type": "new_crawl", "max_depth": 1, "only_new": True}],
        relationship=str(tag.pk),
    )


def remove_defaults(apps, schema_editor):
    create_rules(apps, schema_editor, reverse=True)
    # Dropping a condition could turn a scoped action into one that runs
    # on every update. Leave edited rules and their delivery history intact.
    rules = apps.get_model("api", "Rule").objects.using(schema_editor.connection.alias)
    if rules.exclude(query="", inactive_days=0).exists() or rules.filter(matched_snapshots__isnull=False).exists():
        raise IrreversibleError("Cannot remove rule conditions while rules use searches, delays or snapshot history.")


class Migration(migrations.Migration):
    dependencies = [("api", "0007_rename_outboundwebhook_rule"), ("core", "0069_default_smart_folders")]
    operations = [
        migrations.AddField(model_name="rule", name="query", field=models.TextField(blank=True, default="")),
        migrations.AddField(model_name="rule", name="inactive_days", field=models.PositiveIntegerField(default=0)),
        migrations.AddField(
            model_name="rule",
            name="matched_snapshots",
            field=models.ManyToManyField(to="core.snapshot", related_name="+", blank=True),
        ),
        # Keep schema and fixtures atomic. A rejected downgrade must not
        # commit deletion of some defaults before discovering edited ones.
        migrations.RunPython(create_rules, remove_defaults),
    ]
