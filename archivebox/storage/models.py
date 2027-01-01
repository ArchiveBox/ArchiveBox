from uuid import UUID

from abx_dl.output_files import guess_mimetype
from django.db import models

from django_filesystem_migrations.models import File as BaseFile
from django_compact_uuid import CompactUUIDField, uuid7

from .backends import archive_storage


class File(BaseFile):
    id = CompactUUIDField(primary_key=True, default=uuid7, editable=False)
    path = models.FileField(storage=archive_storage, max_length=4096)
    guess_mimetype = staticmethod(guess_mimetype)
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
        super().save(*args, **kwargs)
