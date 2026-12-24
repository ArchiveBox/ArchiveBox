"""Install persona defaults once on both upgrades and fresh installs."""

from importlib import import_module

from django.db import migrations


def create_defaults(apps, schema_editor):
    from archivebox.config.url_presets import url_presets

    personas = apps.get_model("personas", "Persona").objects.using(schema_editor.connection.alias)
    # Profile names can share a directory across case variants. Only create
    # a missing Default, using the collection's permissions just as 0004 did.
    if not personas.filter(name__iexact="Default").exists():
        permissions = import_module("archivebox.personas.migrations.0004_hydrate_persona_permissions")
        visibility = permissions.resolve_permissions(permissions.raw_base_config(apps), "public")
        personas.create(name="Default", config={"PERMISSIONS": visibility})

    # 0005 ran for everyone, but only fresh init added the browser exclusions.
    # Match the original fixture exactly so private profiles, custom settings
    # and even an explicitly empty denylist survive. Never recreate a deleted
    # Anonymous or reapply these switches when the server starts.
    # SQLite compares JSON as text, including whitespace. Compare the decoded
    # object so equivalent profiles from different versions behave identically.
    anonymous = personas.filter(name__iexact="Anonymous").first()
    if anonymous and anonymous.config == {"PERMISSIONS": "public"}:
        anonymous.config["URL_DENYLIST"] = "\n".join(f"preset:{key}" for key in url_presets()["defaultExclusions"])
        anonymous.save(using=schema_editor.connection.alias, update_fields=["config"])

    if schema_editor.connection.vendor == "sqlite":
        # Only the new profile has an owner FK to check. Avoid scanning
        # unrelated snapshot and result tables under the SQLite writer lock.
        schema_editor.connection.check_constraints(table_names=[personas.model._meta.db_table])
        schema_editor.checked_foreign_keys = True


class Migration(migrations.Migration):
    dependencies = [("personas", "0005_anonymous_persona")]
    # A rollback cannot distinguish a user's profile or settings from ours.
    operations = [migrations.RunPython(create_defaults, migrations.RunPython.noop)]
