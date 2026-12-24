"""Install missing smart folders in collections that already recorded 0069."""

from importlib import import_module

from django.db import migrations


def create_missing_defaults(apps, schema_editor):
    fixture = import_module("archivebox.core.migrations.0069_default_smart_folders")
    alias = schema_editor.connection.alias
    folders = apps.get_model("core", "Folder").objects.using(alias)
    # Only replace the exact shipped rule at its original path. Comparing the
    # entire JSON object preserves any added viewer, limit or other edits.
    email = folders.filter(parent__parent__isnull=True, parent__name="🗂️ Media Types", name="✉️ Email & Calendar").first()
    if email and email.rules == {"query": "domain:mail OR plugins:email OR plugins:calendar OR url:calendar"}:
        email.rules = fixture.EMAIL_AND_CALENDAR
        email.save(using=alias, update_fields=["rules"])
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
