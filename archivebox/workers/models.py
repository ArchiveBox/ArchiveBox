import logging
from pathlib import Path
from typing import ClassVar

from django.db import models
from django_abx_model_workers import ACTIVE_STATE_LEASE_SECONDS as ACTIVE_STATE_LEASE_SECONDS, RETRY_AT_MAX as RETRY_AT_MAX
from django_abx_model_workers.models import ModelWithQueue as BaseModelWithQueue


# Keep the stored terminal state shared by crawls and snapshots.
class QueueStatusChoices(models.TextChoices):
    QUEUED = "queued", "Queued"
    STARTED = "started", "Started"
    PAUSED = "paused", "Paused"
    SEALED = "sealed", "Sealed"


class ModelWithQueue(BaseModelWithQueue):
    StatusChoices = QueueStatusChoices
    FINAL_STATES = (StatusChoices.SEALED,)
    FINAL_OR_ACTIVE_STATES = (*FINAL_STATES, BaseModelWithQueue.ACTIVE_STATE)
    warn_on_save_outside_runner: ClassVar[bool] = True

    class Meta(BaseModelWithQueue.Meta):
        app_label: ClassVar[str] = "workers"
        abstract = True

    package_root = Path(__file__).resolve().parents[1]
    queue_logger = logging.getLogger(__name__)

    @staticmethod
    def outside_runner() -> tuple[str, str | None] | None:
        from archivebox.machine.models import Process

        # Saving a queue row must not register a runtime process merely to
        # produce a warning. Registration probes host/network state and writes
        # logs, work that does not belong in a queue-only HTTP request.
        # Actual command/runner startup still owns Process.current().
        process = Process.current_readonly()
        process_type = process.process_type if process else Process._detect_process_type()
        if process_type != Process.TypeChoices.ORCHESTRATOR:
            root_type = getattr(process.root, "process_type", None) if process else None
            if root_type != Process.TypeChoices.ORCHESTRATOR:
                return process_type, root_type
        return None
