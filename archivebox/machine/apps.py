__package__ = "archivebox.machine"

from django.apps import AppConfig


class MachineConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"

    name = "archivebox.machine"
    label = "machine"  # Explicit label for migrations
    verbose_name = "Machine Info"

    def ready(self):
        from abx_plugins.plugins.base.django import register_webhooks
        from archivebox.api.webhook_events import EVENTS
        from django.db.models.signals import post_delete, pre_delete
        from .models import ConfigSet

        # A global delete receiver would disable bulk fast deletes on unrelated tables.
        pre_delete.connect(ConfigSet.collect_result_processes, sender="core.ArchiveResult")
        post_delete.connect(ConfigSet.delete_result_processes, sender="core.ArchiveResult")
        for source in ConfigSet.source_models:
            post_delete.connect(ConfigSet.clear_created_from, sender=source)

        for model in ("Machine", "NetworkInterface", "Binary"):
            register_webhooks(self.get_model(model))
        register_webhooks(
            self.get_model("Process"),
            events={key: EVENTS[key] for key in ("STARTED", "EXITED")},
            status_events={"running": "STARTED", "exited": "EXITED"},
        )


def register_admin(admin_site):
    from archivebox.machine.admin import register_admin

    register_admin(admin_site)
