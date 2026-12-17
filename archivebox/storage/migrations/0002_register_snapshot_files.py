from django.db import migrations


class Migration(migrations.Migration):
    # Collections that tested this PR already record this name. Keep their
    # migration history valid, but never walk the archive under the init lock.
    dependencies = [("storage", "0001_initial")]
    operations = []
