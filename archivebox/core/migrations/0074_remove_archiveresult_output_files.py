from itertools import batched

from django.db import migrations, transaction


def migrate_files(apps, schema_editor):
    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.storage.inventory import record_files

    using = schema_editor.connection.alias
    old = apps.get_model("core", "ArchiveResult").objects.using(using)
    # Work in snapshot order so siblings in a page share one File. Resolve
    # names from the saved snapshot fields only, even on a cold storage node.
    # Re-running a committed page reuses both the File and its existing link.
    rows = (
        old.exclude(output_files={})
        .order_by("snapshot_id", "modified_at", "pk")
        .values_list(
            "pk",
            "snapshot_id",
            "plugin",
            "process_id",
            "output_files",
        )
    )
    for page in batched(rows.iterator(chunk_size=128), 128):
        snapshots = (
            Snapshot.objects.using(using)
            .select_related("crawl__created_by")
            .only(
                "id",
                "url",
                "bookmarked_at",
                "created_at",
                "crawl__created_by__username",
            )
            .in_bulk({row[1] for row in page})
        )
        results = [
            ArchiveResult(pk=pk, snapshot=snapshots[snapshot_id], plugin=plugin, process_id=process_id, output_files=files)
            for pk, snapshot_id, plugin, process_id, files in page
        ]
        with transaction.atomic(using=using):
            record_files(results, using)


def restore_files(apps, schema_editor):
    from archivebox.storage.models import FileMap

    using = schema_editor.connection.alias
    old = apps.get_model("core", "ArchiveResult").objects.using(using)
    old.update(output_files=FileMap("pk"))
    # An older worker treats every File as published. Leave only verified
    # entries in its catalog after restoring the reports above.
    apps.get_model("storage", "File").objects.using(using).filter(is_registered=False).delete()


class Migration(migrations.Migration):
    atomic = False
    dependencies = [
        ("core", "0073_share_invitation"),
        ("storage", "0004_archiveresultfile"),
    ]
    operations = [
        migrations.RunPython(migrate_files, restore_files),
        migrations.RemoveField(model_name="archiveresult", name="output_files"),
    ]
