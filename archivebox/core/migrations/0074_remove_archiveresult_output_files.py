from itertools import batched, groupby

from django.db import migrations, models, transaction
from django.db.models import Sum


def migrate_files(apps, schema_editor):
    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.storage.inventory import output_summary, record_files

    using = schema_editor.connection.alias
    old = apps.get_model("core", "ArchiveResult").objects.using(using)
    links = apps.get_model("storage", "ArchiveResultFile").objects.using(using)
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
            # Compute the small search filter while the names are in memory.
            filters = [
                old.model(pk=result.pk, output_path_filter=bits)
                for result in results
                if (bits := ArchiveResult.path_filter(result.output_files)) is not None
            ]
            record_files(results, using)
            if filters:
                old.bulk_update(filters, ["output_path_filter"], batch_size=500)

            # The registered File may already contain a later size or MIME
            # than the hook observed. Include earlier pages of the last
            # snapshot too, as a shared file can change across a page break.
            totals = (
                links.filter(archiveresult__snapshot_id__in=snapshots.keys())
                .values_list("archiveresult_id", "archiveresult__output_size", "archiveresult__output_mimetypes", "file__mimetype")
                .annotate(size=Sum("file__size"))
                .order_by("archiveresult_id")
            )
            changed = []
            for (pk, size, mimes), entries in groupby(totals, key=lambda row: row[:3]):
                actual, types = output_summary((length, mime) for *_, mime, length in entries)
                if (actual, types) != (size, mimes):
                    changed.append(old.model(pk=pk, output_size=actual, output_mimetypes=types))
            if changed:
                old.bulk_update(changed, ["output_size", "output_mimetypes"], batch_size=500)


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
        migrations.AddField(model_name="archiveresult", name="output_path_filter", field=models.BinaryField(null=True)),
        migrations.RunPython(migrate_files, restore_files),
        migrations.RemoveField(model_name="archiveresult", name="output_files"),
    ]
