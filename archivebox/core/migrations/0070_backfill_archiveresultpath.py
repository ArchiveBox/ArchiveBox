from importlib import import_module

from django.db import migrations


def backfill_paths(apps, schema_editor):
    insert_paths = import_module("archivebox.core.migrations.0069_archiveresultpath").insert_paths
    sqlite = schema_editor.connection.vendor == "sqlite"
    # The preceding migration installed the write triggers atomically. Use
    # short, restartable batches for existing manifests; ingestion can continue
    # between them even on SQLite collections with millions of archive results.
    last = None
    with schema_editor.connection.cursor() as cursor:
        while True:
            lower = "WHERE id > %s" if last is not None else ""
            cursor.execute(f"SELECT id FROM core_archiveresult {lower} ORDER BY id LIMIT 512", [last] if lower else [])
            ids = cursor.fetchall()
            if not ids:
                break
            high = ids[-1][0]
            bounds = ("a.id > %s AND " if lower else "") + "a.id <= %s AND "
            missing = "NOT EXISTS (SELECT 1 FROM core_archiveresultpath p WHERE p.archive_result_id = a.id) AND "
            sql = insert_paths(sqlite, "a", "FROM core_archiveresult AS a", bounds + missing)
            if not sqlite:
                # PostgreSQL writers may change a manifest during the SELECT.
                # Lock its source row before copying the current keys. SQLite's
                # INSERT ... SELECT already runs under its connection's write lock.
                sql += " FOR UPDATE OF a"
            cursor.execute(sql + " ON CONFLICT (archive_result_id) DO NOTHING", [last, high] if lower else [high])
            last = high


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("core", "0069_archiveresultpath")]
    operations = [migrations.RunPython(backfill_paths, migrations.RunPython.noop)]
