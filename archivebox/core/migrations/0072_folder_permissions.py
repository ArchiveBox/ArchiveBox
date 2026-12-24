from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0071_snapshot_sharing"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="folder",
            name="permissions",
            field=models.CharField(choices=[("public", "Public"), ("private", "Private")], default="public", max_length=16),
        ),
        migrations.AddField(
            model_name="folder",
            name="owner",
            field=models.ForeignKey(
                to=settings.AUTH_USER_MODEL,
                on_delete=models.PROTECT,
                null=True,
                blank=True,
                related_name="+",
                editable=False,
            ),
        ),
        migrations.AddField(
            model_name="folder",
            name="shared_with",
            field=models.ManyToManyField(to=settings.AUTH_USER_MODEL, blank=True, related_name="+", editable=False),
        ),
        migrations.AddField(
            model_name="folder",
            name="editors",
            field=models.ManyToManyField(to=settings.AUTH_USER_MODEL, blank=True, related_name="+", editable=False),
        ),
    ]
