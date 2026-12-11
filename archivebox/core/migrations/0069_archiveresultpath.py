import django.db.models.deletion
from django.db import migrations, models


def insert_paths(sqlite, row, source="", condition=""):
    # One row per manifest keeps repeated result/snapshot IDs out of the
    # index. Newlines preserve literal paths; a query containing a newline
    # checks the original keys to distinguish a separator from a filename.
    insert = "INSERT INTO core_archiveresultpath (archive_result_id, snapshot_id, paths)"
    if sqlite:
        joined = f"SELECT group_concat(j.key, char(10)) FROM json_each({row}.output_files) AS j WHERE typeof(j.key) = 'text'"
        nonempty = f"{row}.output_files <> '{{}}'"
    else:
        keys = f"CASE WHEN jsonb_typeof({row}.output_files) = 'object' THEN {row}.output_files ELSE '{{}}'::jsonb END"
        joined = f"SELECT string_agg(j.key, chr(10)) FROM jsonb_object_keys({keys}) AS j(key)"
        nonempty = f"{row}.output_files <> '{{}}'::jsonb"
    return f"{insert} SELECT {row}.id, {row}.snapshot_id, coalesce(({joined}), '') {source} WHERE {condition}{nonempty}"


def create_path_index(apps, schema_editor):
    # Bulk imports and manifest refreshes can bypass Model.save(). Maintain the
    # searchable keys in the same transaction as their authoritative manifest.
    delete = "DELETE FROM core_archiveresultpath WHERE archive_result_id = OLD.id"
    sqlite = schema_editor.connection.vendor == "sqlite"

    if sqlite:
        for event, statements in (
            ("INSERT", insert_paths(sqlite, "NEW")),
            ("UPDATE OF output_files, snapshot_id, id", f"{delete}; {insert_paths(sqlite, 'NEW')}"),
            ("DELETE", delete),
        ):
            name = event.split()[0].lower()
            guard = (
                "WHEN OLD.output_files IS NOT NEW.output_files OR OLD.snapshot_id IS NOT NEW.snapshot_id OR OLD.id IS NOT NEW.id"
                if name == "update"
                else ""
            )
            schema_editor.execute(
                f"CREATE TRIGGER archivebox_paths_{name} AFTER {event} ON core_archiveresult {guard} BEGIN {statements}; END",
            )
    else:
        schema_editor.execute(f"""
            CREATE FUNCTION archivebox_update_result_paths() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF TG_OP = 'UPDATE' THEN
                    IF OLD.output_files IS NOT DISTINCT FROM NEW.output_files AND OLD.snapshot_id = NEW.snapshot_id AND OLD.id = NEW.id THEN
                        RETURN NEW;
                    END IF;
                END IF;
                IF TG_OP <> 'INSERT' THEN {delete}; END IF;
                IF TG_OP <> 'DELETE' THEN {insert_paths(sqlite, "NEW")}; END IF;
                RETURN NULL;
            END $$
        """)
        schema_editor.execute(
            "CREATE TRIGGER archivebox_paths_changed AFTER INSERT OR UPDATE OF output_files, snapshot_id, id OR DELETE ON core_archiveresult FOR EACH ROW EXECUTE FUNCTION archivebox_update_result_paths()",
        )
    # Index arbitrary substrings on engines with trigram support. SQLite's
    # external-content table stores postings only. Builds without FTS5 can
    # still probe the narrower manifest rows by snapshot ID.
    if sqlite:
        with schema_editor.connection.cursor() as cursor:
            cursor.execute("SELECT sqlite_compileoption_used('ENABLE_FTS5')")
            fts = cursor.fetchone()[0]
        if fts:
            schema_editor.execute(
                "CREATE VIRTUAL TABLE core_archiveresultpath_fts USING fts5(paths, content='core_archiveresultpath', content_rowid='id', tokenize='trigram', detail=none)",
            )
            schema_editor.execute("""
                CREATE TRIGGER archivebox_paths_fts_insert AFTER INSERT ON core_archiveresultpath BEGIN
                    INSERT INTO core_archiveresultpath_fts(rowid, paths) VALUES (NEW.id, NEW.paths);
                END
            """)
            schema_editor.execute("""
                CREATE TRIGGER archivebox_paths_fts_delete AFTER DELETE ON core_archiveresultpath BEGIN
                    INSERT INTO core_archiveresultpath_fts(core_archiveresultpath_fts, rowid, paths) VALUES ('delete', OLD.id, OLD.paths);
                END
            """)
    else:
        with schema_editor.connection.cursor() as cursor:
            cursor.execute("""SELECT installed_version IS NOT NULL, has_database_privilege(current_database(), 'CREATE')
                              FROM pg_available_extensions WHERE name = 'pg_trgm'""")
            available = cursor.fetchone()
        if available and any(available):
            schema_editor.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
            schema_editor.execute("CREATE INDEX archivebox_paths_trgm ON core_archiveresultpath USING gin (paths gin_trgm_ops)")


def drop_path_index(apps, schema_editor):
    if schema_editor.connection.vendor == "sqlite":
        with schema_editor.connection.cursor() as cursor:
            cursor.execute("SELECT type FROM sqlite_master WHERE name = 'core_archiveresultpath_fts'")
            indexed = cursor.fetchone()
        if indexed:
            schema_editor.execute("DROP TRIGGER archivebox_paths_fts_insert")
            schema_editor.execute("DROP TRIGGER archivebox_paths_fts_delete")
            schema_editor.execute("DROP TABLE core_archiveresultpath_fts")
        for name in ("insert", "update", "delete"):
            schema_editor.execute(f"DROP TRIGGER archivebox_paths_{name}")
    else:
        schema_editor.execute("DROP TRIGGER archivebox_paths_changed ON core_archiveresult")
        schema_editor.execute("DROP FUNCTION archivebox_update_result_paths()")


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0068_repair_snapshot_tag_id"),
    ]

    operations = [
        migrations.CreateModel(
            name="ArchiveResultPath",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("paths", models.TextField()),
                (
                    "archive_result",
                    models.OneToOneField(on_delete=django.db.models.deletion.DO_NOTHING, related_name="+", to="core.archiveresult"),
                ),
                ("snapshot", models.ForeignKey(on_delete=django.db.models.deletion.DO_NOTHING, related_name="+", to="core.snapshot")),
            ],
        ),
        migrations.RunPython(create_path_index, drop_path_index),
    ]
