from django.db import migrations


def move_snapshot_rules(apps, schema_editor):
    # Both events ran at the same point. Preserve custom actions and their
    # enabled state. A reverse mass update would also move unrelated rules.
    rules = apps.get_model("api", "Rule").objects.using(schema_editor.connection.alias)
    rules.filter(ref="archivebox.core.models.Snapshot", signal="BEFORE_QUEUE").update(signal="BEFORE_CAPTURE")


class Migration(migrations.Migration):
    dependencies = [("api", "0011_api_key_permissions")]
    operations = [migrations.RunPython(move_snapshot_rules, migrations.RunPython.noop)]
