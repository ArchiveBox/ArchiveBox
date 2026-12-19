from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("api", "0007_rename_outboundwebhook_rule"), ("core", "0069_default_smart_folders")]
    operations = [
        migrations.AddField(model_name="rule", name="query", field=models.TextField(blank=True, default="")),
        migrations.AddField(model_name="rule", name="inactive_days", field=models.PositiveIntegerField(default=0)),
        migrations.AddField(
            model_name="rule",
            name="matched_snapshots",
            field=models.ManyToManyField(to="core.snapshot", related_name="+", blank=True),
        ),
    ]
