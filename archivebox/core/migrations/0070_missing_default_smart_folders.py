"""Install missing smart folders in collections that already recorded 0069."""

from importlib import import_module

from django.db import migrations


def create_missing_defaults(apps, schema_editor):
    fixture = import_module("archivebox.core.migrations.0069_default_smart_folders")
    fixture.create_default_folders(apps, schema_editor)


class Migration(migrations.Migration):
    dependencies = [("core", "0069_default_smart_folders")]
    # Django recorded the original 0069 even when it skipped a populated
    # collection. Reuse its insert-only fixture once so both upgrade paths
    # agree. Reversing cannot safely distinguish edited folders from defaults.
    operations = [
        migrations.RunPython(
            create_missing_defaults,
            migrations.RunPython.noop,
        ),
    ]
