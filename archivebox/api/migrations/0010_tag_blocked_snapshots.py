"""Install an editable rule for future captures without scanning existing snapshots."""

from uuid import NAMESPACE_URL, uuid5

from django.db import migrations


NAME = "🏷️ Tag-blocked-snapshots"
PK = uuid5(NAMESPACE_URL, f"https://archivebox.io/admin/rules/{NAME}")
DEFAULTS = dict(
    ref="archivebox.core.models.Snapshot",
    signal="CAPTURE_COMPLETED",
    enabled=True,
    actions=[
        # Probe this snapshot's tag link directly. The general tags__name
        # search can materialize every blocked ID in a large SQLite collection.
        {"type": "search", "query": "blocked__exact:true ~snapshottag__tag__name__exact:blocked", "periodic": False},
        {"type": "add_tags", "add_tags": "blocked"},
    ],
)


def create_rule(apps, schema_editor):
    rules = apps.get_model("api", "Rule").objects.using(schema_editor.connection.alias)
    # Respect renamed fixtures and independent rules with the same display name.
    if not rules.filter(pk=PK).exists():
        rules.get_or_create(name=NAME, defaults={"pk": PK, **DEFAULTS})


def remove_rule(apps, schema_editor):
    rules = apps.get_model("api", "Rule").objects.using(schema_editor.connection.alias)
    # A rollback must preserve operator edits, delivery history and assigned tags.
    rules.filter(
        pk=PK,
        name=NAME,
        position=0,
        stop_processing=False,
        stop_on_failure=True,
        endpoint="",
        auth_token="",
        headers={},
        keep_last_response=False,
        num_uses_succeeded=0,
        num_uses_failed=0,
        last_response="",
        last_success=None,
        last_failure=None,
        folder_id=None,
        any_folder=False,
        relationship="",
        **DEFAULTS,
    ).delete()


class Migration(migrations.Migration):
    dependencies = [("api", "0009_default_url_rules")]
    operations = [migrations.RunPython(create_rule, remove_rule)]
