"""Keep the recorded dependency for API permissions."""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("api", "0009_default_url_rules")]
    operations = []
