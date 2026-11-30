#!/usr/bin/env bash
set -euo pipefail

install -d -o user -g user /tmp/archivebox-index
cd /tmp/archivebox-index
sudo -Hu user bash -ec '
	source /opt/archivebox/env.sh
	export SEARCH_BACKEND_ENGINE=ripgrep SEARCH_BACKEND_SONIC_ENABLED=False
	ADMIN_USERNAME=demo ADMIN_PASSWORD=demo archivebox init
'

source /opt/archivebox/env.sh
# Keep migration results and the login accounts. ArchiveBox creates a new machine,
# persona, collection ID and signing key on each browser's writable data disk.
/opt/archivebox/tools/archivebox/bin/python - <<'PY'
import sqlite3

from archivebox.core.domain_grouping import domain_key_from_url

with sqlite3.connect("index.sqlite3") as db:
    # VACUUM must load the same function as ArchiveBox's generated domain column.
    db.create_function("archivebox_reversed_domain", 1, domain_key_from_url, deterministic=True)
    db.execute("PRAGMA foreign_keys=ON")
    for table in ("machine_process", "machine_binary", "machine_networkinterface", "machine_machine", "personas_persona"):
        db.execute(f"DELETE FROM {table}")
    assert db.execute(
        "SELECT username, password LIKE '!%', is_superuser, is_staff FROM auth_user ORDER BY username"
    ).fetchall() == [("demo", 0, 1, 1), ("system", 1, 1, 1)]
    db.execute("UPDATE auth_user SET password = '!' WHERE username = 'system'")
    # Keep sessions and build-machine state out of every browser's new collection.
    schema_tables = {"auth_permission", "auth_user", "django_content_type", "django_migrations", "sqlite_sequence"}
    # The smart folder migration creates the collection-wide Inbox.
    if db.execute("SELECT name FROM sqlite_schema WHERE name = 'core_folder'").fetchone():
        assert db.execute("SELECT name, parent_id, created_by_id FROM core_folder").fetchall() == [("📥 Inbox", None, None)]
        schema_tables.add("core_folder")
    for (table,) in db.execute("SELECT name FROM sqlite_schema WHERE type = 'table'"):
        if table not in schema_tables:
            identifier = '"' + table.replace('"', '""') + '"'
            assert db.execute(f"SELECT 1 FROM {identifier} LIMIT 1").fetchone() is None, table
    assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    db.commit()
    db.execute("PRAGMA journal_mode=DELETE")
    db.execute("VACUUM")
    assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
PY
gzip -n -c index.sqlite3 > /tmp/archivebox-index.sqlite3.gz
