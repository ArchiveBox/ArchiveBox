from django.db import migrations, models


def restore_files(apps, schema_editor):
    from archivebox.storage.models import FileMap

    # A downgrade needs the original column populated for captures written
    # by the new code. Leave unconverted manifests byte-for-byte intact.
    using = schema_editor.connection.alias
    old = apps.get_model("core", "ArchiveResult").objects.using(using)
    links = apps.get_model("storage", "ArchiveResultFile").objects.using(using)
    old.filter(legacy_output_files={}, pk__in=links.values("archiveresult_id")).update(legacy_output_files=FileMap("pk"))
    apps.get_model("storage", "File").objects.using(using).filter(is_registered=False).delete()


class Migration(migrations.Migration):
    atomic = False
    dependencies = [
        ("core", "0073_share_invitation"),
        ("storage", "0004_archiveresultfile"),
    ]
    operations = [
        # Keep the physical JSON column. Renaming only the model field lets
        # existing installations start without rewriting any result rows.
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RenameField(model_name="archiveresult", old_name="output_files", new_name="legacy_output_files"),
                migrations.AlterField(
                    model_name="archiveresult",
                    name="legacy_output_files",
                    field=models.JSONField(db_column="output_files", default=dict, editable=False),
                ),
            ],
        ),
        migrations.AddField(model_name="archiveresult", name="output_path_filter", field=models.BinaryField(null=True)),
        migrations.RunPython(migrations.RunPython.noop, restore_files),
    ]
