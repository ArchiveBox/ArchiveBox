from uuid import UUID

from abx_dl.output_files import guess_mimetype
from django.db import models
from django.db.models.functions import Length

from archivebox.uuid_compat import CompactUUIDField, uuid7

from .backends import archive_storage


class RegisteredFiles(models.Manager):
    def get_queryset(self):
        # Storage workers use the catalog as evidence of publication. A
        # hook can report a path before its bytes have finished uploading.
        return super().get_queryset().filter(is_registered=True)


class File(models.Model):
    objects = RegisteredFiles()
    all_objects: models.Manager["File"] = models.Manager()
    is_registered = models.BooleanField(default=True, db_default=True)
    id = CompactUUIDField(primary_key=True, default=uuid7, editable=False)
    path = models.FileField(storage=archive_storage, max_length=4096)
    mimetype = models.TextField(blank=True, default="", null=True)
    sha256 = models.CharField(max_length=64, null=True, blank=True, editable=False)
    size = models.PositiveBigIntegerField(default=0, null=True)
    snapshot_id: UUID | None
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
            if not self._state.adding:
                # A FileField write can replace bytes without changing their length.
                self.sha256 = None
            self.mimetype = self.mimetype or guess_mimetype(self.path.name)
            if kwargs.get("update_fields") is not None:
                kwargs["update_fields"] = {*kwargs["update_fields"], "size", "mimetype", "sha256"}
        super().save(*args, **kwargs)


class ArchiveResultFile(models.Model):
    # Multiple hooks may name the same File differently. Keep only their
    # original key and per-report attributes here. The physical path, size,
    # producer and MIME belong to the single File shared by all readers.
    archiveresult_id: UUID
    file_id: UUID
    archiveresult = models.ForeignKey("core.ArchiveResult", on_delete=models.CASCADE, related_name="file_links", db_index=False)
    file = models.ForeignKey(File, on_delete=models.CASCADE, related_name="result_links")
    path = models.TextField()
    metadata = models.JSONField(default=dict)

    class Meta:
        # Extend the usual FK index with one integer. This narrows exact
        # filename probes even for thousands of responses without indexing
        # a second copy of each long URL or exceeding PostgreSQL's key limit.
        indexes = [models.Index("archiveresult", Length("path"), name="result_file_path_len")]


class FileMap(models.Func):
    """Read a result's reported keys with current file metadata in one query."""

    def __init__(self, result):
        # A filtered relation (e.g. result__pk in crawl budgets) must read
        # both sources from the same joined ArchiveResult.
        prefix, separator, _ = result.rpartition("__")
        super().__init__(result, prefix + separator + "legacy_output_files", output_field=models.JSONField())

    @staticmethod
    def aggregate(connection):
        # Preserve missing size versus known empty bytes. Preview selection
        # sorts keys explicitly because PostgreSQL JSONB also reorders keys.
        if connection.vendor == "postgresql":
            return """jsonb_object_agg(link.path, link.metadata ||
                jsonb_strip_nulls(jsonb_build_object('size', stored.size,
                    'mimetype', stored.mimetype)) ORDER BY link.id)"""
        return """json_group_object(link.path, json_patch(link.metadata,
            json_object('size', stored.size, 'mimetype', stored.mimetype)))"""

    def as_sql(self, compiler, connection, function=None, template=None, arg_joiner=None, **extra_context):
        key, params = compiler.compile(self.source_expressions[0])
        legacy, _ = compiler.compile(self.source_expressions[1])
        # A report switches sources only after its final link is durable.
        # CASE prevents both a duplicate read and a partial list during backfill.
        # Strip the SQLite JSON subtype when packing list rows. Otherwise
        # the outer JSON array would decode every nested file mapping.
        suffix = " || ''" if connection.vendor == "sqlite" else ""
        return (
            f"""CASE WHEN {legacy} <> '{{}}' THEN {legacy}
            ELSE (SELECT COALESCE({self.aggregate(connection)}, '{{}}')
            FROM storage_archiveresultfile link JOIN storage_file stored ON stored.id = link.file_id
            WHERE link.archiveresult_id = {key}) END{suffix}""",
            params,
        )
