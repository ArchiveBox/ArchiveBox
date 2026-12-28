"""URL discovery exclusions are installed by their owning plugins."""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("api", "0008_default_snapshot_rules")]
    operations = []
