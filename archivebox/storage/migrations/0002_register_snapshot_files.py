from django.db import migrations


def populate_files(apps, schema_editor):
    from archivebox.core.models import Snapshot
    from archivebox.storage.inventory import register_snapshots

    using = schema_editor.connection.alias
    result_model = apps.get_model("core", "ArchiveResult")
    file_model = apps.get_model("storage", "File")
    # Use Snapshot.output_dir for all historical filesystem layouts. Limit
    # the live projection to columns present at core.0068.
    snapshots = (
        Snapshot.objects.using(using)
        .select_related("crawl__created_by")
        .only("id", "fs_version", "timestamp", "url", "bookmarked_at", "created_at", "crawl__created_by__username")
        .order_by("pk")
    )
    remaining = snapshots
    while page := list(remaining[:64]):
        register_snapshots(page, result_model, file_model, using)
        remaining = snapshots.filter(pk__gt=page[-1].pk)


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("storage", "0001_initial")]
    operations = [migrations.RunPython(populate_files, migrations.RunPython.noop)]
