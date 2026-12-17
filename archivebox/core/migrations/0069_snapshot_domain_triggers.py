from django.db import migrations

from archivebox.core.domain_grouping import ReversedDomainField


class AlterDomainField(migrations.AlterField):
    """Keep the indexed values when converting the stored generated column."""

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        old = from_state.apps.get_model(app_label, self.model_name)
        new = to_state.apps.get_model(app_label, self.model_name)
        if not self.allow_migrate_model(schema_editor.connection.alias, new):
            return
        before = old._meta.get_field(self.name)
        after = new._meta.get_field(self.name)
        if schema_editor.connection.vendor == "sqlite":
            # A normal AlterField rejects changes to generated columns. One
            # rebuild copies the stored keys and reinstalls all declared indexes.
            schema_editor._remake_table(old, alter_fields=[(before, after)])
        elif after.generated:
            # PostgreSQL versions without SET EXPRESSION must recompute the
            # generated column and recreate its index on rollback.
            schema_editor.execute("DROP TRIGGER core_snapshot_reversed_domain ON core_snapshot")
            schema_editor.execute("DROP FUNCTION archivebox_set_reversed_domain()")
            schema_editor.remove_field(old, before)
            schema_editor.add_field(new, after)
            schema_editor.add_index(new, next(index for index in new._meta.indexes if index.name == "snapshot_reversed_domain_idx"))
        else:
            # A database initialized with LC_CTYPE=C only lowercases ASCII.
            # Prefer PostgreSQL's own Unicode mapping, then ICU or libc where
            # available, without requiring an extension or changing index order.
            collation = None
            with schema_editor.connection.cursor() as cursor:
                cursor.execute("SELECT lower('Ü') = 'ü'")
                if not cursor.fetchone()[0]:
                    cursor.execute(
                        """
                        SELECT collname FROM pg_catalog.pg_collation
                        WHERE collnamespace = 'pg_catalog'::regnamespace
                          AND collname IN ('pg_c_utf8', 'und-x-icu', 'C.UTF-8', 'C.utf8')
                          AND collencoding IN (-1, pg_char_to_encoding(current_setting('server_encoding')))
                        ORDER BY CASE collname WHEN 'pg_c_utf8' THEN 0 WHEN 'und-x-icu' THEN 1 ELSE 2 END
                        LIMIT 1
                        """,
                    )
                    if row := cursor.fetchone():
                        collation = "pg_catalog." + schema_editor.quote_name(row[0])
            key = "archivebox_reversed_domain(NEW.url)"
            if collation:
                key = f"lower({key} COLLATE {collation})"
            # DROP EXPRESSION retains the existing values and the C-collated
            # index. A BEFORE trigger can supply the key in the original write.
            schema_editor.execute("ALTER TABLE core_snapshot ALTER COLUMN reversed_domain DROP EXPRESSION")
            schema_editor.execute("ALTER TABLE core_snapshot ALTER COLUMN reversed_domain SET DEFAULT ''")
            schema_editor.execute(
                f"""
                CREATE FUNCTION archivebox_set_reversed_domain() RETURNS trigger
                LANGUAGE plpgsql AS $$
                BEGIN
                    NEW.reversed_domain := {key};
                    RETURN NEW;
                END
                $$
                """,
            )
            schema_editor.execute(
                """
                CREATE TRIGGER core_snapshot_reversed_domain
                BEFORE INSERT OR UPDATE OF url, reversed_domain ON core_snapshot
                FOR EACH ROW EXECUTE FUNCTION archivebox_set_reversed_domain()
                """,
            )
            if collation:
                schema_editor.execute(
                    f"UPDATE core_snapshot SET reversed_domain = lower(reversed_domain COLLATE {collation}) "
                    f"WHERE reversed_domain <> lower(reversed_domain COLLATE {collation})",
                )


class Migration(migrations.Migration):
    dependencies = [("core", "0068_repair_snapshot_tag_id")]
    operations = [
        AlterDomainField(
            model_name="snapshot",
            name="reversed_domain",
            field=ReversedDomainField(editable=False, blank=True, db_default=""),
        ),
    ]
