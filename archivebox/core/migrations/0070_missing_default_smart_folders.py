"""Install missing smart folders in collections that already recorded 0069."""

from importlib import import_module

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("core", "0069_default_smart_folders")]
    # Django recorded the original 0069 even when it skipped a populated
    # collection. Reuse its insert-only fixture once so both upgrade paths
    # agree. Reversing cannot safely distinguish edited folders from defaults.
    operations = [
        migrations.RunPython(
            import_module("archivebox.core.migrations.0069_default_smart_folders").create_default_folders,
            migrations.RunPython.noop,
        ),
    ]
