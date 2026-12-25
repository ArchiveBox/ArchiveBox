"""Replay phase measurements without request identifiers."""

import asyncio
import json
import logging
import os
import re
import sys
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import PurePath
from subprocess import Popen
from time import perf_counter

from django.conf import settings
from django.utils.crypto import salted_hmac

_SCOPE_KEY = "archivebox.replay_timing"
REPLAY_PREHEADER_BUILT = "archivebox.replay_preheader_built"
REPLAY_PREHEADER_CANCELLED = "archivebox.replay_preheader_cancelled"
REPLAY_PREHEADER_OPERATION = "archivebox.replay_preheader_operation"
REPLAY_PREHEADER_TIMEOUT_AT = "archivebox.replay_preheader_timeout_at"
logger = logging.getLogger(__name__)


def mark_replay_phase(request, phase):
    scope = getattr(request, "scope", {})
    if phase == "replay_built" and (built := scope.get(REPLAY_PREHEADER_BUILT)) is not None:
        built()
    timing = scope.get(_SCOPE_KEY)
    if timing is not None:
        timing[0].setdefault(phase, perf_counter())


@contextmanager
def measure_replay_phase(request, phase):
    timing = getattr(request, "scope", {}).get(_SCOPE_KEY)
    if timing is None:
        yield
        return
    durations = timing[1]
    started = perf_counter()
    try:
        yield
    finally:
        durations[phase] = durations.get(phase, 0.0) + perf_counter() - started


@dataclass(slots=True)
class ReplayIOOperation:
    phase: str
    started_at: float
    thread_id: int
    native_thread_id: int
    reported: bool = False
    storage: bool = True
    cancelled: bool = False
    _process: Popen | None = field(default=None, repr=False)
    _process_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def attach_process(self, process):
        with self._process_lock:
            self._process = process
            if self.cancelled:
                process.kill()

    def detach_process(self, process):
        with self._process_lock:
            if self._process is process:
                self._process = None
            return not self.cancelled

    def cancel(self):
        with self._process_lock:
            self.cancelled = True
            if self._process is not None:
                self._process.kill()

    @property
    def process_id(self):
        process = self._process
        return process.pid if process is not None else None

    def lookup_stage(self):
        from archivebox.misc.replay_open import LOOKUP_STAGES

        process = self._process
        lookup_stage = getattr(process, "lookup_stage", None)
        if lookup_stage is None:
            return ""
        try:
            stage = LOOKUP_STAGES[lookup_stage[0]]
        except ValueError:  # The worker retired during this slow-path sample.
            return ""
        return stage if self._process is process else ""

    @property
    def wait_id(self):
        return f"{self.native_thread_id}:{round(self.started_at * 1_000_000)}"


@contextmanager
def measure_replay_io(request, operation, *, storage=True):
    pending = getattr(request, "scope", {}).get(REPLAY_PREHEADER_OPERATION)
    active = previous = None
    if pending is not None:
        active = ReplayIOOperation(operation, perf_counter(), threading.get_ident(), threading.get_native_id(), storage=storage)
        previous, pending[0] = pending[0], active
    try:
        with measure_replay_phase(request, operation):
            yield active
    finally:
        if pending is not None and active is not None:
            pending[0] = previous
            if active.reported:
                log_format = (
                    "Replay storage wait returned: wait=%s phase=%s elapsed_ms=%.1f"
                    if active.storage
                    else "Replay preheader work returned: wait=%s phase=%s elapsed_ms=%.1f"
                )
                logging.getLogger("uvicorn.error").info(
                    log_format,
                    active.wait_id,
                    active.phase,
                    (perf_counter() - active.started_at) * 1000,
                )


def _storage_parent_groups(path):
    from archivebox.config.constants import CONSTANTS

    # A cold LOOKUP can wait on any parent, even if the leaf differs. Keep the
    # comparison lexical: resolving an alias could block on the same mount.
    if not isinstance(path, PurePath):
        return ()
    root = CONSTANTS.ARCHIVE_DIR
    try:
        parents = path.relative_to(root).parts[:-1]
    except ValueError:
        return ()
    if not parents or ".." in parents:
        return ()
    depths = list(range(1, min(len(parents), 8) + 1))
    if len(parents) > 8:
        depths.append(len(parents))
    return tuple(
        f"{depth}:{salted_hmac('archivebox.replay-storage-parent', os.fsencode(root.joinpath(*parents[:depth])), algorithm='sha256').hexdigest()[:16]}"
        for depth in depths
    )


def replay_io_callsite(thread_id):
    return replay_io_sample(thread_id)[0]


def replay_io_sample(thread_id, *, include_parent_groups=False):
    include_parent_groups = include_parent_groups and settings.REPLAY_PHASE_TIMING
    # Only sample slow calls. Avoid logging every entry in a directory
    # that may contain thousands of outputs.
    frame = sys._current_frames().get(thread_id)
    rewrite_stage = ""
    restore_stage = ""
    restore_seen = False
    while frame is not None:
        module = frame.f_globals.get("__name__")
        caller = frame.f_back
        # Preserve the first (deepest) stage so the upload waiter isn't
        # mistaken for its enclosing remote open. Only report it for restore.
        if not restore_stage:
            function = frame.f_code.co_qualname
            if module == "archivebox.misc.db" and function == "wait_for_storage_upload":
                restore_stage = "upload_wait"
            elif module == "archivebox.storage.backends" and function == "read_remote":
                restore_stage = "remote_open"
            elif (module, function) in {
                ("botocore.response", "StreamingBody.read"),
                ("botocore.response", "StreamingBody.iter_chunks"),
                ("django.core.files.base", "File.chunks"),
            }:
                restore_stage = "remote_body"
            elif (
                caller is not None
                and caller.f_globals.get("__name__") == "archivebox.storage.backends"
                and caller.f_code.co_qualname == "ArchiveStorage.restore"
            ):
                if module == "threading" and function == "Semaphore.acquire":
                    restore_stage = "download_permit"
                elif module == "tempfile" or (module in {"pathlib", "pathlib._local"} and function == "Path.mkdir"):
                    restore_stage = "local_file"
        if module == "archivebox.storage.backends" and frame.f_code.co_qualname == "ArchiveStorage.restore":
            restore_seen = True
        if module == "archivebox.plugins.discovery" and frame.f_code.co_name == "rewrite_plugin_replay_document":
            state = frame.f_locals
            name = state.get("_active_plugin")
            if name is not None:
                rewrite_stage = " rewrite_stage=hook"
                if type(name) is str and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,47}", name):
                    rewrite_stage += f" rewrite_plugin={name}"
            else:
                rewrite_stage = " rewrite_stage=dispatch" if "matched" in state else " rewrite_stage=provider_resolution"
        # A legacy root lookup can wait in several Path probes. Only name the
        # direct probe so deeper work and other models keep the existing fallback.
        if (
            module in {"pathlib", "pathlib._abc", "pathlib._local"}
            and frame.f_code.co_name in {"exists", "is_symlink", "resolve"}
            and caller is not None
            and (
                (caller.f_globals.get("__name__") == "archivebox.core.models" and caller.f_code.co_qualname == "Snapshot.output_dir")
                or (caller.f_globals.get("__name__") == "archivebox.misc.replay_open" and caller.f_code.co_name == "select_output_root")
            )
        ):
            path = frame.f_locals.get("self") if include_parent_groups and frame.f_code.co_name != "resolve" else None
            return f"output_dir:{caller.f_lineno}:{frame.f_code.co_name}", _storage_parent_groups(path) if path is not None else ()
        if module == "archivebox.misc.serve_static" or (
            module == "archivebox.core.views" and frame.f_code.co_name == "_plugin_full_preview_response"
        ):
            path = frame.f_locals.get("fullpath") if include_parent_groups and frame.f_code.co_name == "_open_archive_path" else None
            callsite = f"{frame.f_code.co_name}:{frame.f_lineno}"
            if frame.f_code.co_name == "open_source" and restore_seen and restore_stage:
                callsite += f" restore_stage={restore_stage}"
            if frame.f_code.co_name == "_rewrite_replay_document_for_request":
                callsite += rewrite_stage
            # The same containment open can check the directory or one of its links.
            if (
                module == "archivebox.misc.serve_static"
                and frame.f_code.co_name == "_resolve_existing_path"
                and caller is not None
                and caller.f_globals.get("__name__") == module
                and caller.f_code.co_name == "_resolve_contained_path"
                and (index := caller.f_back) is not None
                and index.f_globals.get("__name__") == module
                and index.f_code.co_name == "_render_directory_index"
            ):
                callsite += f" caller={index.f_code.co_name}:{index.f_lineno}"
            return callsite, _storage_parent_groups(path) if path is not None else ()
        frame = caller
    return "not-in-storage-handler", ()


def replay_io_syscall(native_thread_id, *, process_id=None):
    if sys.platform != "linux":
        return None
    try:
        # Read only the first token; the rest of this proc record contains
        # syscall arguments and user-space addresses.
        digits = bytearray()
        task = f"/proc/{process_id}/task/{process_id}" if process_id is not None else f"/proc/self/task/{native_thread_id}"
        with open(f"{task}/syscall", "rb", buffering=0) as record:
            while (byte := record.read(1)).isdigit():
                digits.extend(byte)
        if digits and byte in (b" ", b"\t", b"\n"):
            return int(digits), os.uname().machine
    except OSError:
        pass
    return None


def replay_io_kernel_wait(native_thread_id, *, process_id=None):
    if sys.platform != "linux":
        return None
    try:
        # Only exact positives classify the wait. Never report the raw symbol.
        task = f"/proc/{process_id}/task/{process_id}" if process_id is not None else f"/proc/self/task/{native_thread_id}"
        with open(f"{task}/wchan", "rb", buffering=0) as record:
            symbol = record.read(64).strip()
    except OSError:
        return None
    if symbol == b"request_wait_answer":
        return "fuse"
    if symbol == b"d_alloc_parallel":
        # A parallel dentry wait does not identify the filesystem or lookup owner.
        return "dentry_parallel"
    if symbol == b"folio_wait_bit_common":
        # Buffered I/O can sleep waiting for a page; this does not identify the filesystem.
        return "folio_wait"
    return None


def active_replay_http_span():
    # The optional monitoring plugin owns SDK import, sampling, and span
    # creation. The host only annotates an HTTP span that's already active.
    if (trace := sys.modules.get("opentelemetry.trace")) is not None:
        span = trace.get_current_span()
        if span.is_recording():
            attributes = getattr(span, "attributes", None) or {}
            if "http.method" in attributes or "http.request.method" in attributes:
                return span


def _milliseconds(seconds):
    return min(86_400_000, max(0, round(seconds * 1000)))


def record_replay_preheader_timeout(span, operation, observed_at, admission_elapsed):
    if span is None or not span.is_recording():
        return
    from opentelemetry.trace import StatusCode

    # Admission sends its response outside the tracing middleware. The inner
    # application's HTTP status and completed phases need not describe that 504.
    attributes = {
        "archivebox.replay.preheader_response_status_code": 504,
        "archivebox.replay.preheader_admission_elapsed_ms": _milliseconds(admission_elapsed),
    }
    if operation is not None:
        attributes["archivebox.replay.preheader_operation"] = operation.phase
        attributes["archivebox.replay.preheader_operation_elapsed_ms"] = _milliseconds(observed_at - operation.started_at)
    span.set_attributes(attributes)
    span.set_status(StatusCode.ERROR)


def _attach_slow_phases(span, phases, durations, observed_at, timeout_at, final_body):
    if span is None or not span.is_recording() or "replay_route" not in phases:
        return
    ingress = phases["ingress"]
    if observed_at - ingress < 1.0:
        return

    attributes = {
        f"archivebox.replay.{phase}_ms": _milliseconds(phases[phase] - ingress)
        for phase in (
            "timezone_entry",
            "replay_route",
            "replay_entry",
            "replay_built",
            "headers_ready",
            "headers_sent",
            "body_ready",
            "body_sent",
        )
        if phase in phases
    }
    attributes.update(
        {
            f"archivebox.replay.{phase}_duration_ms": _milliseconds(durations[phase])
            for phase in (
                "replay_request_config",
                "replay_result_metadata",
                "output_lookup",
                "output_root_lookup",
                "output_path_open",
                "casefold_lookup",
                "output_inode_stat",
                "validate_output_target",
                "source_open",
                "source_read",
                "document_transform",
                "prepare_output",
                "directory_scan",
                "render",
            )
            if phase in durations
        },
    )
    if timeout_at is not None:
        attributes["archivebox.replay.preheader_timeout_ms"] = _milliseconds(timeout_at - ingress)
        attributes["archivebox.replay.after_timeout_observed_ms"] = _milliseconds(observed_at - timeout_at)
    elif final_body:
        attributes["archivebox.replay.final_body_ready_ms"] = _milliseconds(observed_at - ingress)
    span.set_attributes(attributes)


class ReplayPhaseObserver:
    """Observe the real ASGI exchange; never consume, buffer or alter messages.

    Attach slow phases only to an existing sampled HTTP span. When local
    timing is enabled, log at most one slow record per minute per worker.
    Offsets begin at ASGI entry, not socket acceptance. timezone_entry marks
    the existing sync middleware boundary, after Security/Health middleware;
    replay_entry follows URL/host resolution and authorization. Body offsets
    separate response preparation and ASGI send backpressure; only the local
    observer can measure cleanup after the tracing middleware ends its span.
    """

    def __init__(self, application):
        self.application = application
        self.last_report = float("-inf")
        self.report_lock = threading.Lock()

    async def __call__(self, scope, receive, send):
        local = settings.REPLAY_PHASE_TIMING
        if scope["type"] != "http" or scope.get("method") not in {"GET", "HEAD"}:
            return await self.application(scope, receive, send)
        if not local and "opentelemetry.trace" not in sys.modules:
            return await self.application(scope, receive, send)
        host = next((value for name, value in scope.get("headers", ()) if name == b"host"), b"")
        path = scope.get("path", "")
        family = "snapshot" if path.startswith("/web/") else "replay" if host.startswith(b"snap-") else None
        span = active_replay_http_span() if family is not None or path.startswith("/snapshot/") else None
        local = local and family is not None
        if not local and span is None:
            return await self.application(scope, receive, send)
        phases = {"ingress": perf_counter()}
        durations = {}
        scope = {**scope, _SCOPE_KEY: (phases, durations)}
        timeout = scope.get(REPLAY_PREHEADER_TIMEOUT_AT)
        status = None
        outcome = "complete"
        response_complete = False
        longest_body_gap = 0.0
        longest_body_send = 0.0
        last_body_send = None

        async def observed_send(message):
            nonlocal status, response_complete, last_body_send, longest_body_gap, longest_body_send
            kind = message["type"]
            final_body = kind == "http.response.body" and not message.get("more_body", False)
            timeout_at = timeout() if timeout is not None else None
            if timeout_at is not None:
                # Admission sent outside this observer and drops Django's late
                # messages. Don't record them as another client response.
                if final_body:
                    _attach_slow_phases(span, phases, durations, perf_counter(), timeout_at, final_body=True)
                await send(message)
                return
            first_body = kind == "http.response.body" and bool(message.get("body")) and "body_ready" not in phases
            if kind == "http.response.start":
                status = message["status"]
                phases["headers_ready"] = perf_counter()
            if kind != "http.response.body":
                await send(message)
                if kind == "http.response.start":
                    phases["headers_sent"] = perf_counter()
                return
            ready = perf_counter()
            if first_body:
                phases["body_ready"] = ready
            if last_body_send is not None:
                longest_body_gap = max(longest_body_gap, ready - last_body_send)
            if final_body:
                # OTel's ASGI instrumentation ends the span after this send,
                # before Django completes its final cleanup.
                _attach_slow_phases(span, phases, durations, ready, None, final_body=True)
            await send(message)
            sent = perf_counter()
            if first_body:
                phases["body_sent"] = sent
            longest_body_send = max(longest_body_send, sent - ready)
            last_body_send = sent
            if final_body:
                response_complete = True
                phases["response_sent"] = sent

        try:
            return await self.application(scope, receive, observed_send)
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except Exception:
            outcome = "error"
            raise
        finally:
            finished = perf_counter()
            phases["finished"] = finished
            timeout_at = timeout() if timeout is not None else None
            _attach_slow_phases(span, phases, durations, finished, timeout_at, final_body=False)
            if timeout_at is not None:
                status = 504
                phases["preheader_timeout"] = timeout_at
                outcome = "timed_out"
            if outcome == "complete" and not response_complete:
                outcome = "incomplete" if "headers_sent" in phases else "no_response"
            if local and finished - phases["ingress"] >= 1.0:
                with self.report_lock:
                    report = finished - self.last_report >= 60.0
                    if report:
                        self.last_report = finished
                if report:
                    logger.info(
                        "Replay phases %s",
                        json.dumps(
                            {
                                "family": family,
                                "status": status,
                                "outcome": outcome,
                                "longest_body_gap_ms": round(longest_body_gap * 1000, 1),
                                "longest_body_send_ms": round(longest_body_send * 1000, 1),
                                "phase_ms": {name: round((value - phases["ingress"]) * 1000, 1) for name, value in phases.items()},
                            },
                            sort_keys=True,
                        ),
                    )
