"""Use the generic retry hint for collections with the original default."""

from hashlib import sha256
from importlib import import_module
import json
from uuid import NAMESPACE_URL, uuid5

from django.db import migrations


def update_retry(apps, schema_editor):
    name = "↻ Auto-retry-failed-snapshots"
    pk = uuid5(NAMESPACE_URL, f"https://archivebox.io/admin/rules/{name}")
    rules = apps.get_model("api", "Rule").objects.using(schema_editor.connection.alias)
    original = rules.filter(
        pk=pk,
        name=name,
        enabled=True,
        signal="PERIODIC",
        ref="archivebox.core.models.Snapshot",
        folder_id=None,
        any_folder=False,
        relationship="",
        position=0,
        stop_processing=False,
        stop_on_failure=True,
        endpoint="",
        auth_token="",
        headers={},
        keep_last_response=False,
    )
    # The original installer could run with or without optional retry clauses.
    # Match both shipped versions exactly to preserve custom searches and code.
    actions = original.values_list("actions", flat=True).first()
    if actions and sha256(json.dumps(actions, sort_keys=True).encode()).hexdigest() in {
        "10b65ec9d133e502799d24017cb16448f5d5251770700cc16c88b56e1a0387da",
        "e8e4464238fd9b73c600cde34f2fd05669a07ae913093095a5341d4d80e9028f",
    }:
        defaults = import_module("archivebox.api.migrations.0008_default_snapshot_rules")
        original.filter(actions=actions).update(actions=defaults.retry_actions())


class Migration(migrations.Migration):
    dependencies = [("api", "0012_snapshot_before_capture")]
    operations = [migrations.RunPython(update_retry, migrations.RunPython.noop)]
