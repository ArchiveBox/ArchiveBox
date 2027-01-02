"""Older grants lack timestamps, so leave their history unknown."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("personas", "0006_default_persona_and_anonymous_exclusions")]
    operations = [
        migrations.AddField(model_name="persona", name="burned_at", field=models.DateTimeField(editable=False, null=True)),
    ]
