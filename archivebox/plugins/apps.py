__package__ = "archivebox.plugins"

from django.apps import AppConfig


class PluginsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "archivebox.plugins"
    verbose_name = "Plugins"

    def ready(self):
        # Fail before the first request so a collision cannot depend on which
        # user opens a particular mode or preview first.
        from .discovery import get_file_preview_providers, get_snapshot_list_views, snapshot_cards

        snapshot_cards()
        get_snapshot_list_views()
        get_file_preview_providers()
