"""Apply one saved Rule to existing records, using the editor's event inputs."""

import json
import os
import signal
import sys
from contextlib import contextmanager
from collections.abc import Iterable
from time import monotonic
from typing import cast

from django.core.exceptions import ValidationError
from django.db import connection, OperationalError, transaction
from django.db.models import Exists, Model, OuterRef
from django.utils import timezone
from signal_webhooks.settings import webhook_settings
from signal_webhooks.utils import model_from_reference

from archivebox.api.models import Rule
from archivebox.core.smart_folders import RuleQuery
from archivebox.api.snapshot_rules import matching_snapshots, outputs_idle
from archivebox.api.webhook_actions import bulk_tag_action, apply_tags
from archivebox.api.webhook_events import can_run, event_payload, executing_webhook, relationship_fields
from archivebox.api.webhooks import deliver_webhooks
from archivebox.config import CONSTANTS
from archivebox.core.models import ArchiveResult, Snapshot
from archivebox.machine.models import Process
from archivebox.search.interpreter import MAX_SECONDS
from archivebox.misc.db import sqlite_immediate_transaction_mode
from django_abx_search.pagination.db import preview_query_budget, preview_timed_out

BATCH_SIZE = 1024


def matching_objects(rule, candidates, compiler, *, chunk_size=BATCH_SIZE):
    """One input per event, including the concrete scope of a wildcard."""
    model, event = candidates.model, rule.signal
    statuses = [name for name, value in getattr(model, "webhook_status_events", {}).items() if value == event]
    if statuses:
        candidates = candidates.filter(status__in=statuses)
    elif event == "TAGGED":
        links = candidates.filter(tags__isnull=False) if rule.relationship == "*" else candidates.filter(tags=rule.relationship)
        for pk, tag_id, name in (
            links.order_by("pk", "tags__pk").values_list("pk", "tags__pk", "tags__name").iterator(chunk_size=chunk_size)
        ):
            yield pk, {"tag_id": tag_id, "tag_name": name}
        return
    elif event == "FOLDER_ENTERED":
        folders = compiler.folders if rule.any_folder else [str(rule.folder_id)]
        for folder_id in folders:
            for pk in (
                candidates.filter(compiler.folder(folder_id)).order_by("pk").values_list("pk", flat=True).iterator(chunk_size=chunk_size)
            ):
                yield pk, {"folder_id": folder_id}
        return
    elif event == "M2M_ADD":
        for field in relationship_fields(model):
            if not rule.relationship or field.name == rule.relationship:
                links = candidates.filter(**{field.name + "__isnull": False}).order_by("pk").distinct()
                for pk in links.values_list("pk", flat=True).iterator(chunk_size=chunk_size):
                    yield pk, {"relationship": field.name}
        return
    elif event in {"BEFORE_QUEUE", "BEFORE_CAPTURE"}:
        candidates = candidates.filter(status="queued")
        if model is Snapshot:
            candidates = candidates.filter(archiveresult__isnull=True)
    elif event not in {"UPDATE", "CREATE"} and not (model is Snapshot and event in {"CAPTURE_COMPLETED", "PERIODIC"}):
        # Plugins own their event-only metadata. Give them the bounded queryset
        # so they can select records and supply the same kwargs as webhook_event.
        if callable(select := getattr(model, "webhook_matches", None)):
            yield from cast(Iterable[tuple[object, dict]], select(event, candidates))
        return
    if model is ArchiveResult and rule.query:
        from archivebox.search.advanced import result_query

        candidates = candidates.filter(result_query(rule.query))
    if model is Snapshot:
        # Like snapshot_page, walk the ordered ID range and probe each ID.
        # Otherwise SQLite can scan the entire status index on every page.
        if connection.vendor == "sqlite":
            predicate = matching_snapshots(rule, Snapshot.objects.filter(pk=OuterRef("pk")), compiler)
            candidates = candidates.filter(Exists(predicate))
        else:
            candidates = matching_snapshots(rule, candidates, compiler)
    for pk in candidates.order_by("pk").values_list("pk", flat=True).iterator(chunk_size=chunk_size):
        yield pk, {}


def preview_objects(rule):
    from archivebox.api.webhook_actions import rendered_crawl_url, rendered_request

    def planned_action(action, obj, payload):
        if action["type"] == "http_request":
            return rendered_request(action, payload)
        if action["type"] == "new_crawl":
            snapshot = obj.snapshot if isinstance(obj, ArchiveResult) else obj
            return {**action, "url": rendered_crawl_url(action, payload, snapshot)}
        return {"type": action["type"]}

    model = cast(type[Model], model_from_reference(rule.ref))
    # Keep the first five inputs even when an exact total would require
    # a full scan. Small cursor fetches let sparse searches return early.
    matches = []
    count = 0
    complete = False
    deadline = monotonic() + 0.1
    try:
        with preview_query_budget("default", 100):
            for match in matching_objects(rule, model._default_manager.all(), RuleQuery(), chunk_size=5):
                # Keep the first cursor batch for the preview even if compiling
                # the rule used the budget. SQL still has its own deadline.
                if count >= 5 and monotonic() >= deadline:
                    break
                count += 1
                if count <= 5:
                    matches.append(match)
                if count >= BATCH_SIZE:
                    break
            else:
                complete = True
    except OperationalError as error:
        if not preview_timed_out(error):
            raise
    examples = []
    objects = model._default_manager.in_bulk([pk for pk, _ in matches])
    for pk, metadata in matches:
        if obj := objects.get(pk):
            payload = event_payload(obj, rule.signal, **metadata)
            actions = rule.actions[1:] if rule.query else rule.actions
            examples.append(
                {
                    "id": str(pk),
                    "label": getattr(obj, "title", None) or getattr(obj, "name", None) or getattr(obj, "url", None) or str(pk),
                    "payload": payload,
                    "actions": [planned_action(a, obj, payload) for a in actions],
                },
            )
    return {"objects": examples, "count": count, "complete": complete}


def runs():
    return Process.objects.filter(process_type=Process.TypeChoices.WORKER, worker_type="rules")


def progress(job):
    state = json.loads(job.stdout)
    if job.status == "exited" and state["status"] in {"running", "pausing", "cancelling"}:
        state.update(status="failed", error="Worker exited before completion.")
    return {"id": str(job.pk), **state}


def launch(rule, *, previous=None):
    from archivebox.services.process_service import ProcessService

    model = cast(type[Model], model_from_reference(rule.ref))
    if not can_run(model, rule.signal):
        raise ValidationError("This event requires a live change.")
    # An edit invalidates the checkpoint. Health updates only touch modified_at.
    state = dict(
        rule_id=str(rule.pk),
        name=rule.name,
        updated=rule.updated.isoformat(),
        status="running",
        matched=0,
        succeeded=0,
        failed=0,
        scanned=0,
        cursor=None,
        until=None,
        started=timezone.now().isoformat(),
        error="",
    )
    if previous:
        old = json.loads(previous.stdout)
        if old["status"] != "paused" or old["updated"] != state["updated"]:
            raise ValidationError("Start a new run for the saved rule.")
        state = {**old, "status": "running"}
    else:
        last = model._default_manager.order_by("-pk").values_list("pk", flat=True).first()
        state["until"] = str(last) if last is not None else None

    parent = Process.current()
    job = Process(
        machine_id=parent.machine_id,
        parent=parent,
        process_type=Process.TypeChoices.WORKER,
        worker_type="rules",
        stdout=json.dumps(state),
        env={"ARCHIVEBOX_RULE_ID": str(rule.pk)},
    )
    job.pwd = str(CONSTANTS.LOGS_DIR / "rules" / str(job.pk))
    job.cmd = [
        sys.executable,
        "-c",
        "from archivebox.config.django import setup_django; setup_django(); from archivebox.api.rule_runs import run; import sys; run(sys.argv[1])",
        str(job.pk),
    ]
    with transaction.atomic():
        if previous and not runs().filter(pk=previous.pk, stdout=previous.stdout).update(stdout=json.dumps({**state, "status": "resumed"})):
            raise ValidationError("This run already resumed.")
        job.save()
    try:
        ProcessService.launch(job)
    except OSError as error:
        runs().filter(pk=job.pk).update(stdout=json.dumps({**state, "status": "failed", "error": str(error)}))
        raise ValidationError(str(error)) from error
    return job


def control(job, action):
    # Compare and swap so a pause request cannot roll back the worker's cursor.
    for _ in range(8):
        state = json.loads(job.stdout)
        if action == "resume":
            return launch(Rule.objects.get(pk=state["rule_id"]), previous=job)
        transitions = {
            ("running", "pause"): "pausing",
            ("running", "cancel"): "cancelling",
            ("paused", "cancel"): "cancelled",
            ("pausing", "cancel"): "cancelling",
        }
        if not (target := transitions.get((state["status"], action))):
            raise ValidationError("This run has already stopped.")
        new = json.dumps({**state, "status": target})
        if runs().filter(pk=job.pk, stdout=job.stdout).update(stdout=new):
            job.stdout = new
            return job
        job.refresh_from_db(fields=["stdout"])
    raise ValidationError("Progress changed. Please try again.")


@contextmanager
def match_timeout():
    # The worker is its own process. Limit each selection independently of
    # slow external actions, and interrupt a blocked database inside the engine.
    def expired(*args):
        raise TimeoutError("Rule search timed out.")

    previous = None
    if hasattr(signal, "setitimer"):
        previous = signal.signal(signal.SIGALRM, expired)
        signal.setitimer(signal.ITIMER_REAL, MAX_SECONDS)
    try:
        with preview_query_budget("default", int(MAX_SECONDS * 1000)):
            yield
    finally:
        if hasattr(signal, "setitimer"):
            signal.setitimer(signal.ITIMER_REAL, 0)
            if previous is not None:
                signal.signal(signal.SIGALRM, previous)


def run(process_id):
    from archivebox.services.process_service import ProcessService

    # A saved command can outlive a paused worker. Only the registered
    # interpreter may advance that attempt or publish its exit status.
    job = runs().get(pk=process_id)
    # Bind the validated worker so in-process actions can record their
    # parent with current_readonly() even after the launcher exits.
    if job.pid != os.getpid() or job.status != Process.StatusChoices.RUNNING or Process.current().pk != job.pk:
        raise ValidationError("Process does not belong to this rule run.")
    token = executing_webhook.set(True)
    try:
        ProcessService.run(job, lambda: run_rule(job))
    finally:
        executing_webhook.reset(token)


def run_rule(job):
    """Keyset pagination keeps the scan bounded as actions change membership."""
    state = json.loads(job.stdout)

    def checkpoint(status=None):
        # A simultaneous control request changes only status, never the counts.
        while True:
            current = json.loads(job.stdout)["status"]
            state["status"] = status or {"pausing": "paused", "cancelling": "cancelled"}.get(current, current)
            updated = json.dumps(state)
            if runs().filter(pk=job.pk, stdout=job.stdout).update(stdout=updated, modified_at=timezone.now()):
                job.stdout = updated
                return state["status"] == "running"
            job.refresh_from_db(fields=["stdout"])

    try:
        rule = Rule.objects.get(pk=state["rule_id"])
        model = cast(type[Model], model_from_reference(rule.ref))
        compiler = RuleQuery()
        candidates = model._default_manager.order_by("pk")
        if state["until"] is not None:
            candidates = candidates.filter(pk__lte=state["until"])
        if any(f.name == "created_at" for f in model._meta.concrete_fields):
            candidates = candidates.filter(created_at__lte=state["started"])

        def keep_running():
            if not Rule.objects.filter(pk=rule.pk, updated=state["updated"]).exists():
                state["error"] = "Rule changed. Start a new run."
                return checkpoint("paused")
            return checkpoint()

        action = bulk_tag_action(rule)
        while keep_running():
            with match_timeout():
                page = candidates.filter(pk__gt=state["cursor"]) if state["cursor"] else candidates
                ids = list(page.values_list("pk", flat=True)[:BATCH_SIZE]) if state["until"] is not None else []
                if not ids:
                    checkpoint("completed")
                    return
                # Close every read cursor before making changes or running scripts.
                matches = list(matching_objects(rule, page.filter(pk__lte=ids[-1]), compiler))
            if not matches:
                state["scanned"] += len(ids)
                state["cursor"] = str(ids[-1])
            elif action:
                # Commit the tags and cursor together so resume never counts a batch twice.
                with sqlite_immediate_transaction_mode("default"), transaction.atomic():
                    apply_tags(rule, action, [pk for pk, _ in matches])
                    state["succeeded"] += len(matches)
                    state["matched"] += len(matches)
                    state["cursor"] = str(ids[-1])
                    state["scanned"] += len(ids)
                    if not checkpoint():
                        return
            else:
                # A wildcard can supply several inputs for one record. Finish its
                # sequence before pausing, then resume strictly after that record.
                inputs = {}
                for pk, metadata in matches:
                    inputs.setdefault(pk, []).append(metadata)
                for pk in ids:
                    if pk in inputs:
                        if not keep_running():
                            return
                        obj = model._default_manager.filter(pk=pk).first()
                        if isinstance(obj, Snapshot) and any(a["type"] == "seal_snapshot" for a in rule.actions):
                            if (
                                not outputs_idle(obj)
                                or not matching_snapshots(
                                    rule,
                                    Snapshot.objects.filter(pk=pk, modified_at=obj.modified_at, retry_at=obj.retry_at),
                                    compiler,
                                ).exists()
                            ):
                                obj = None
                        if obj:
                            for metadata in inputs[pk]:
                                ok = deliver_webhooks(
                                    obj,
                                    webhook_settings.SERIALIZER(obj),
                                    rule.signal,
                                    metadata=metadata,
                                    subscriptions=[rule],
                                )
                                state["succeeded" if ok else "failed"] += 1
                                state["matched"] += 1
                    state["scanned"] += 1
                    state["cursor"] = str(pk)
    except Exception as error:
        state["error"] = str(error)[:512]
        checkpoint("failed")
        raise
