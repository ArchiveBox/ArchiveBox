from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0070_missing_default_smart_folders"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="snapshot",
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
            model_name="snapshot",
            name="shared_with",
            field=models.ManyToManyField(to=settings.AUTH_USER_MODEL, blank=True, related_name="+", editable=False),
        ),
        migrations.AddField(
            model_name="snapshot",
            name="editors",
            field=models.ManyToManyField(to=settings.AUTH_USER_MODEL, blank=True, related_name="+", editable=False),
        ),
    ]
