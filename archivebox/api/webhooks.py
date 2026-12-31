__package__ = "archivebox.api"

from typing import Any, cast
from collections.abc import Callable
import logging

from django.db import transaction
from django.db.models import Q, QuerySet
from django.db.models.signals import pre_delete
from asgiref.sync import async_to_sync
from signal_webhooks.handlers import build_client_kwargs_by_hook_id, default_hook_handler, fire_webhooks
from signal_webhooks.utils import get_webhook_model
from signal_webhooks.typing import METHOD_SIGNALS
from signal_webhooks.utils import reference_for_model
from archivebox.api.webhook_events import (
    RELATIONSHIP_EVENTS,
    TAG_EVENTS,
    active_relationship,
    event_options,
    executing_webhook,
    action_in_progress,
    event_payload,
    unsubscribed_instance,
)


logger = logging.getLogger(__name__)


def serialize_webhook(instance):
    from signal_webhooks.serializers import webhook_serializer

    custom = getattr(instance, "webhook_data", None)
    if callable(custom):
        return custom()

    # Django stores the current fields on the serializer while reading related
    # rows. Concurrent hooks can clear or overwrite one another's payload if
    # they share signal_webhooks' module-level serializer.
    return type(webhook_serializer)().serialize([instance])


def load_deferred_fields_for_delete_webhook(sender, instance, using, **kwargs) -> None:
    """Materialize deferred fields while DELETE webhook rows still exist.

    Admin lists defer large fields, but signal_webhooks serializes all concrete
    fields in post_delete. Loading one then would query an already-deleted row
    and drop the event. Hydrate only deferred fields on webhook-enabled models
    here, preserving the normal list-query optimization.
    """
    from signal_webhooks.handlers import find_hook_handler
    from signal_webhooks.utils import reference_for_model

    ref = reference_for_model(type(instance))
    deferred_fields = instance.get_deferred_fields()
    if not deferred_fields or find_hook_handler(ref, "DELETE") is None:
        return

    instance.refresh_from_db(using=using, fields=deferred_fields)


def register_delete_webhook_field_loader() -> None:
    pre_delete.connect(
        load_deferred_fields_for_delete_webhook,
        dispatch_uid="archivebox.load_deferred_fields_for_delete_webhook",
        weak=False,
    )


def warning_error_handler(hook: Any, error: Exception | None) -> None:
    if error is not None:
        logger.warning("Rule %r HTTP delivery failed: %s", hook.name, error)
        return

    logger.warning("Rule %r HTTP delivery returned a non-success response.", hook.name)


def transaction_on_commit_task_handler(hook: Callable[..., None], **kwargs: Any) -> None:
    if action_in_progress():
        return
    if hook is default_hook_handler and kwargs["method"] in ("CREATE", "UPDATE") and unsubscribed_instance.get() is kwargs["instance"]:
        return
    if hook is default_hook_handler and kwargs["method"] in RELATIONSHIP_EVENTS and (relationship := active_relationship.get()):
        kwargs["metadata"] = {**kwargs.get("metadata", {}), "relationship": relationship}
    # Freeze normal event inputs at the transition. CREATE must wait for the
    # model's initialization transaction (including Snapshot tag defaults).
    payload = (
        None
        if kwargs["method"] == "CREATE"
        else event_payload(
            kwargs["instance"],
            kwargs["method"],
            data=kwargs["data"],
            **kwargs.get("metadata", {}),
        )
    )

    def run_webhook() -> None:
        try:
            if hook is default_hook_handler:
                # The library's asyncio.run() cannot return to an enclosing
                # sync_to_async worker to persist delivery results. Use the
                # matching asgiref bridge, with the DB reads materialized first.
                deliver_webhooks(kwargs["instance"], kwargs["data"], kwargs["method"], metadata=kwargs.get("metadata", {}), payload=payload)
            else:
                hook(**kwargs)
        except Exception:
            logger.warning("Rule failed after transaction commit.", exc_info=True)

    try:
        transaction.on_commit(run_webhook)
    except Exception:
        logger.warning("Could not schedule rule after transaction commit.", exc_info=True)


def deliver_webhooks(instance, data, method, *, metadata=None, subscriptions=None, payload=None):
    from archivebox.api.webhook_actions import execute_actions
    from django_model_workers.claims import after_lifecycle_locks

    metadata = metadata or {}
    # The package's lookup table knows CRUD/M2M aliases. Additional lifecycle
    # events use their exact signal name, on the same Rule model.
    if subscriptions is None:
        hooks = get_webhook_model().objects.filter(
            ref=reference_for_model(type(instance)),
            signal__in=(*METHOD_SIGNALS.get(method, ()), method),
            enabled=True,
        )
        if method in {"FOLDER_ENTERED", "FOLDER_LEFT"}:
            hooks = hooks.filter(Q(folder_id=metadata["folder_id"]) | Q(any_folder=True))
        if method in TAG_EVENTS:
            hooks = hooks.filter(relationship__in=["*", str(metadata["tag_id"])])
        if method in RELATIONSHIP_EVENTS:
            hooks = hooks.filter(relationship__in=["", metadata.get("relationship", "")])
        hooks = list(hooks)
        if any(hook.query for hook in hooks):
            from archivebox.core.smart_folders import RuleQuery
            from archivebox.api.snapshot_rules import matching_snapshots, rule_search

            compiler = RuleQuery() if instance._meta.label_lower == "core.snapshot" else None
            scope = type(instance).objects.filter(pk=instance.pk)
            selected = []
            for hook in hooks:
                if not hook.query:
                    selected.append(hook)
                    continue
                with rule_search(hook):
                    if hook.ref == "archivebox.core.models.ArchiveResult":
                        from archivebox.search.advanced import result_query

                        matched = scope.filter(result_query(hook.query))
                    else:
                        matched = matching_snapshots(hook, scope, compiler)
                    if matched.exists():
                        selected.append(hook)
            hooks = selected
    else:
        hooks = subscriptions
    if not hooks:
        return True
    token = executing_webhook.set(True)
    succeeded = True
    try:
        payload = payload if payload is not None else event_payload(instance, method, data=data, **metadata)
        for index, subscription in enumerate(hooks):
            external = not subscription.actions or any(
                action["type"] in {"http_request", "python", "shell"} for action in subscription.actions
            )
            if external and not event_options(type(instance), method).get("blocking"):
                # A post-save callback can still be inside the crawl's lifecycle
                # lock even after DB commit. Its HTTP/subprocess work may need
                # that same lock. Hold back later rules only when this rule
                # can stop them. A crawl claim can last hours, and independent
                # native actions must run when each snapshot commits.
                remaining = hooks[index:] if subscription.stop_processing else [subscription]

                def after_release(remaining=remaining):
                    try:
                        if method != "DELETE" and instance.pk:
                            try:
                                instance.refresh_from_db()
                            except type(instance).DoesNotExist:
                                pass  # HTTP/script payload still describes the committed event.
                        deliver_webhooks(instance, data, method, metadata=metadata, subscriptions=remaining, payload=payload)
                    except Exception:
                        logger.warning("Rule failed after lifecycle lock release.", exc_info=True)

                if after_lifecycle_locks(after_release):
                    if subscription.stop_processing:
                        return succeeded
                    continue
            if subscription.actions:
                success = execute_actions(subscription, instance, method, payload)
            else:
                # Preserve the original payload, HTTP client settings and delivery
                # status semantics for already configured endpoint-only webhooks.
                # Both upstream handlers only iterate hooks. Keep the selected
                # instance so the delivery result below observes its updated status.
                hooks = cast(QuerySet, [subscription])
                client_kwargs = build_client_kwargs_by_hook_id(hooks)
                async_to_sync(fire_webhooks)(hooks, data, client_kwargs)
                success = not subscription.last_failure or bool(
                    subscription.last_success and subscription.last_success > subscription.last_failure,
                )
            subscription.increment_health_stats(success)
            succeeded = succeeded and success
            if not success and subscription.stop_processing:
                break
    finally:
        executing_webhook.reset(token)
    return succeeded
