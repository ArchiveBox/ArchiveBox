from django.apps import AppConfig


class PersonasConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "archivebox.personas"
    label = "personas"

    def ready(self):
        from abx_plugins.plugins.base.django import register_webhooks

        from django.db.models.signals import m2m_changed, post_save

        from archivebox.core.models import Folder, Snapshot
        from archivebox.core.signals import snapshot_folders_changed
        from archivebox.personas.sharing import record_grant, record_membership, record_moves

        register_webhooks(self.get_model("Persona"))
        for model in (Folder, Snapshot):
            m2m_changed.connect(record_grant, sender=model.shared_with.through)
            post_save.connect(record_membership, sender=model)
        snapshot_folders_changed.connect(record_moves)
