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
export DATA_DIR="$PWD"
# Keep migration results and the login accounts. ArchiveBox creates a new machine,
# persona, collection ID and signing key on each browser's writable data disk.
uv run --no-project --no-sync --python /venv/bin/python python - <<'PY'
import json
from archivebox.config.django import setup_django
from django.db import connection

# VACUUM evaluates generated columns; use ArchiveBox's backend so its domain
# functions are registered exactly as they are during ordinary migrations.
setup_django()
connection.ensure_connection()
with connection.connection as db:
    db.execute("PRAGMA foreign_keys=ON")
    for table in ("machine_process", "machine_binary", "machine_networkinterface", "machine_machine", "personas_persona"):
        db.execute(f"DELETE FROM {table}")
    assert db.execute(
        "SELECT username, password LIKE '!%', is_superuser, is_staff FROM auth_user ORDER BY username"
    ).fetchall() == [("demo", 0, 1, 1), ("system", 1, 1, 1)]
    db.execute("UPDATE auth_user SET password = '!' WHERE username = 'system'")
    # Keep sessions and build-machine state out of every browser's new collection.
    # The Inbox is initial migration data, not a captured folder from the build.
    folders = db.execute("SELECT name, parent_id, created_by_id, rules FROM core_folder").fetchall()
    assert len(folders) == 1 and folders[0][:3] == ("📥 Inbox", None, None)
    assert json.loads(folders[0][3]) == {"op": "NOT", "rules": [{"field": "folder", "lookup": "in_folder", "value": "*"}]}
    schema_tables = {"auth_permission", "auth_user", "core_folder", "django_content_type", "django_migrations", "sqlite_sequence"}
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
