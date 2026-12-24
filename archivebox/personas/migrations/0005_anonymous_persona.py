"""Create the public Anonymous Persona once for new and existing collections."""

from django.db import migrations


def create_anonymous_persona(apps, schema_editor):
    personas = apps.get_model("personas", "Persona").objects.using(schema_editor.connection.alias)
    # Seed once for every collection so deleting Anonymous survives restarts.
    # Different spellings can share a browser profile on disk. Keep the owner's
    # existing Persona and its permissions, even when the spelling differs.
    if not personas.filter(name__iexact="Anonymous").exists():
        personas.create(name="Anonymous", config={"PERMISSIONS": "public"})


class Migration(migrations.Migration):
    dependencies = [("personas", "0004_hydrate_persona_permissions")]
    # A rollback must preserve edits, sync state and references from later crawls.
    operations = [migrations.RunPython(create_anonymous_persona, migrations.RunPython.noop)]
