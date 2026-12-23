from uuid import UUID

from abx_dl.output_files import guess_mimetype
from django.db import models

from archivebox.uuid_compat import CompactUUIDField, uuid7

from .backends import archive_storage


class File(models.Model):
    id = CompactUUIDField(primary_key=True, default=uuid7, editable=False)
    path = models.FileField(storage=archive_storage, max_length=4096)
    mimetype = models.TextField(blank=True, default="")
    size = models.PositiveBigIntegerField(default=0)
    snapshot = models.ForeignKey("core.Snapshot", on_delete=models.CASCADE, null=True, blank=True)
    archiveresult_id: UUID | None
    archiveresult = models.ForeignKey("core.ArchiveResult", on_delete=models.SET_NULL, null=True, blank=True)

    # A result can be removed independently, and later readers can reference
    # the same bytes. Keep the original producer available for both cases.
    process_id: UUID | None
    process = models.ForeignKey("machine.Process", on_delete=models.SET_NULL, null=True, blank=True)

    def save(self, *args, **kwargs):
        if self._state.adding and self.archiveresult_id and not self.process_id:
            self.process_id = self.archiveresult.process_id
        # FileField.save() commits the bytes before calling the model's save().
        # Manifest imports use bulk_create, so they never touch file contents.
        if self.path and self.path.name and (kwargs.get("update_fields") is None or "path" in kwargs["update_fields"]):
            # Backfill can register manifest entries before their bytes are
            # available. An unrelated metadata save must retain that size.
            try:
                self.size = self.path.size
            except FileNotFoundError:
                if self._state.adding:
                    raise
            self.mimetype = self.mimetype or guess_mimetype(self.path.name)
            if kwargs.get("update_fields") is not None:
                kwargs["update_fields"] = {*kwargs["update_fields"], "size", "mimetype"}
        super().save(*args, **kwargs)
