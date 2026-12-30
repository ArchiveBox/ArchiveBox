import inspect
import logging
from pathlib import Path
from typing import Any, ClassVar

from django_model_workers import ACTIVE_STATE_LEASE_SECONDS as ACTIVE_STATE_LEASE_SECONDS, RETRY_AT_MAX as RETRY_AT_MAX
from django_model_workers.models import ModelWithQueue as BaseModelWithQueue

logger = logging.getLogger(__name__)
MODULE_PATH = Path(__file__).resolve()
REPO_ROOT = MODULE_PATH.parents[2]
PACKAGE_ROOT = MODULE_PATH.parents[1]


class ModelWithQueue(BaseModelWithQueue):
    warn_on_save_outside_runner: ClassVar[bool] = True

    class Meta(BaseModelWithQueue.Meta):
        app_label: ClassVar[str] = "workers"
        abstract = True

    def save(self, *args: Any, **kwargs: Any) -> None:
        from archivebox.machine.models import Process

        # Saving a queue row must not register a runtime process merely to
        # produce a warning. Registration probes host/network state and writes
        # logs, work that does not belong in a queue-only HTTP request.
        # Actual command/runner startup still owns Process.current().
        process = Process.current_readonly()
        process_type = process.process_type if process else Process._detect_process_type()
        if self.warn_on_save_outside_runner and not self._state.adding and process_type != Process.TypeChoices.ORCHESTRATOR:
            root_type = getattr(process.root, "process_type", None) if process else None
            if root_type != Process.TypeChoices.ORCHESTRATOR:
                caller = "<unknown>"
                frame = inspect.currentframe()
                frame = frame.f_back if frame is not None else None
                try:
                    while frame is not None:
                        frame_path = Path(frame.f_code.co_filename).resolve()
                        if frame_path == MODULE_PATH:
                            frame = frame.f_back
                            continue
                        if frame_path.is_relative_to(PACKAGE_ROOT) and frame_path.name == "models.py" and frame.f_code.co_name == "save":
                            frame = frame.f_back
                            continue
                        if "site-packages" in frame_path.parts:
                            frame = frame.f_back
                            continue
                        try:
                            caller_path = frame_path.relative_to(REPO_ROOT)
                        except ValueError:
                            caller_path = frame_path
                        caller = f"{caller_path}:{frame.f_lineno}"
                        break
                finally:
                    del frame
                logger.warning(
                    "%s.save() outside runner process: id=%s status=%s retry_at=%s process=%s root=%s caller=%s",
                    type(self).__name__,
                    self.pk,
                    self.status,
                    self.retry_at,
                    process_type,
                    root_type,
                    caller,
                )
        super().save(*args, **kwargs)
