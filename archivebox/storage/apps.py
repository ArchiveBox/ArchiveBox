from django.apps import AppConfig


class StorageConfig(AppConfig):
    name = "archivebox.storage"

    def ready(self):
        from django.db.models.signals import post_delete, pre_delete
        from .cleanup import queue_deletion, queue_persona_deletion

        pre_delete.connect(queue_persona_deletion, sender="personas.Persona")
        pre_delete.connect(queue_deletion, sender="core.Snapshot")
        pre_delete.connect(queue_deletion, sender="crawls.Crawl")
        # A second hook for the same plugin may still own the directory.
        post_delete.connect(queue_deletion, sender="core.ArchiveResult")
