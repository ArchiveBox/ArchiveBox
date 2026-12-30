"""Edit rules and their folder scopes."""

import json
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db import IntegrityError, OperationalError
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_POST, require_safe, require_http_methods
from signal_webhooks.utils import model_from_reference

from archivebox.core.permissions import superuser_required
from archivebox.core.admin_site import archivebox_admin
from archivebox.core.models import Folder, Tag
from archivebox.core.widgets import TagEditorWidget
from archivebox.plugins.discovery import get_plugin_catalog, get_rule_plugins
from archivebox.plugins.documentation import get_plugin_documentation

from . import rule_runs
from .models import Rule
from .webhook_actions import configurable_fields
from .webhook_events import RELATIONSHIP_EVENTS, TAG_EVENTS, can_run, event_catalog, signal_choices


def tag_scope(hook):
    if hook.signal not in TAG_EVENTS:
        return None
    scope = hook.relationship
    return int(scope) if scope.isascii() and scope.isdecimal() else scope or None


def webhook_data(hook, tag_names=None):
    tag_id = tag_scope(hook)
    if type(tag_id) is int:
        tag_name = tag_names.get(tag_id) if tag_names is not None else Tag.objects.filter(pk=tag_id).values_list("name", flat=True).first()
    else:
        tag_name = None
    # The existing encrypted auth_token stays server-side, including when editing
    # a legacy HTTP-only webhook. It must never become a browser-side API preset.
    actions = hook.actions or (
        [{"type": "http_request", "method": "POST", "endpoint": hook.endpoint, "headers": hook.headers}] if hook.endpoint else []
    )
    return {
        "id": str(hook.pk),
        "name": hook.name,
        "plugin": hook.plugin,
        "is_default": hook.is_default,
        "ref": hook.ref,
        "signal": hook.signal,
        "updated": hook.updated.isoformat(),
        "enabled": hook.enabled,
        "folder_id": "*" if hook.any_folder else str(hook.folder_id) if hook.folder_id else None,
        "tag_id": tag_id,
        "tag_name": tag_name,
        "relationship": (hook.relationship or "*") if hook.signal in RELATIONSHIP_EVENTS else None,
        "actions": actions,
        "stop_processing": hook.stop_processing,
        "stop_on_failure": hook.stop_on_failure,
        "has_auth_token": bool(hook.auth_token),
        "keep_last_response": hook.keep_last_response,
        "last_success": hook.last_success,
        "last_failure": hook.last_failure,
        "num_uses_succeeded": hook.num_uses_succeeded,
        "num_uses_failed": hook.num_uses_failed,
        "last_response": hook.last_response if hook.keep_last_response else "",
    }


def editor_data():
    rules = list(Rule.objects.order_by("created_at", "pk"))
    tag_ids = {scope for hook in rules if type(scope := tag_scope(hook)) is int}
    tag_names = dict(Tag.objects.filter(pk__in=tag_ids).values_list("pk", "name"))
    hooks = [webhook_data(hook, tag_names) for hook in rules]
    folder_ids = {hook["folder_id"] for hook in hooks if hook["folder_id"] not in (None, "*")}
    folder_ids.update(
        action["folder_id"] for hook in hooks for action in hook["actions"] if action.get("type") == "folder" and action.get("folder_id")
    )
    fields = configurable_fields()
    return {
        "hooks": hooks,
        "models": event_catalog(),
        "signal_labels": dict(signal_choices()),
        "folders": Folder.picker_choices(Folder.objects.filter(pk__in=folder_ids).only("name", "parent")),
        "plugins": sorted(get_plugin_catalog()),
        "config_fields": sorted(fields),
        "append_fields": sorted(key for key, metadata in fields.items() if metadata["schema"].get("x-append")),
        "tag_editor": str(TagEditorWidget().render("webhook_action_tags_TOKEN", None)),
    }


@superuser_required
@require_GET
@ensure_csrf_cookie
def index(request):
    from archivebox.search.advanced import result_fields

    operators = []
    lookups = []
    for name, spec in result_fields().specs.items():
        operators.append({"key": name, "description": spec["label"], "icon": "file", "choices": [k for k, _ in spec["choices"]]})
        lookups.append(([name], {op: op for op in spec["operators"]}))
    return render(
        request,
        "api/webhooks.html",
        {
            **archivebox_admin.each_context(request),
            "title": "Rules",
            "webhook_editor": editor_data(),
            "result_operators": json.dumps(operators),
            "result_lookups": json.dumps({"fields": lookups}),
            "rule_plugins": {name: get_plugin_documentation(name)["docs_url"] for name in set(get_rule_plugins().values())},
        },
    )


@superuser_required
@require_safe
def legacy_model_redirect(request, suffix=""):
    """Keep old admin bookmarks without offering another way to edit rules."""
    target = (suffix or "").partition("/")[0]
    if target == "add":
        return redirect(reverse("rules:index", query={"rule": "new"}))
    if target:
        try:
            rule_id = UUID(target).hex
        except ValueError:
            pass
        else:
            return redirect(reverse("rules:index", query={"rule": rule_id}))
    return redirect("rules:index")


@superuser_required
@require_GET
def data(request):
    return JsonResponse(editor_data())


def submitted_rule(request):
    payload = json.loads(request.body)
    if not isinstance(payload, dict):
        raise ValidationError("Expected a rule object.")
    # Ignore extra editor metadata without assigning arbitrary model fields.
    editable = {
        "name",
        "ref",
        "signal",
        "enabled",
        "folder_id",
        "actions",
        "stop_processing",
        "stop_on_failure",
        "keep_last_response",
    }
    for field in ("enabled", "stop_processing", "stop_on_failure", "clear_auth_token", "keep_last_response"):
        if field in payload and not isinstance(payload[field], bool):
            raise ValidationError(f"{field} must be a boolean.")
    if "auth_token" in payload and not isinstance(payload["auth_token"], str):
        raise ValidationError("auth_token must be a string.")
    hook = get_object_or_404(Rule, pk=payload["id"]) if payload.get("id") else Rule(created_by=request.user)
    previous_signal = hook.signal
    for field in editable:
        if field in payload:
            value = payload[field]
            if field == "folder_id":
                hook.any_folder = value == "*"
                value = None if hook.any_folder else value
            setattr(hook, field, value)
    if "relationship" in payload:
        value = payload["relationship"]
        if value is not None and not isinstance(value, str):
            raise ValidationError("Relationship must be a string.")
        if hook.signal not in TAG_EVENTS:
            hook.relationship = "" if value in (None, "*") else value
        elif value not in (None, ""):
            raise ValidationError("Choose a tag for a tag event.")
    if hook.signal != previous_signal and (hook.signal in TAG_EVENTS) != (previous_signal in TAG_EVENTS):
        if hook.signal in TAG_EVENTS or "relationship" not in payload:
            hook.relationship = ""
    if "tag_id" in payload:
        value = payload["tag_id"]
        if value is not None and (hook.signal not in TAG_EVENTS or (value != "*" and (type(value) is not int or value <= 0))):
            raise ValidationError("Choose an existing tag or Any tag for a tag event.")
        if hook.signal in TAG_EVENTS:
            hook.relationship = "" if value is None else str(value)
    if payload.get("relationship") == "*" and hook.signal not in RELATIONSHIP_EVENTS:
        raise ValidationError("Choose a relationship for a relationship event only.")
    if payload.get("clear_auth_token"):
        hook.auth_token = ""
    elif payload.get("auth_token"):
        hook.auth_token = payload["auth_token"]
    hook.full_clean()
    return hook


def validation_error(error):
    return JsonResponse({"error": "; ".join(error.messages) if isinstance(error, ValidationError) else "Invalid rule data."}, status=400)


@superuser_required
@require_POST
def save(request):
    try:
        hook = submitted_rule(request)
        hook.save()
    except (ValidationError, ValueError, TypeError, IntegrityError) as error:
        return validation_error(error)
    return JsonResponse({"hook": webhook_data(hook)})


@superuser_required
@require_POST
def delete(request, rule_id):
    get_object_or_404(Rule, pk=rule_id).delete()
    return JsonResponse({"deleted": True})


@superuser_required
@require_POST
def preview(request):
    try:
        hook = submitted_rule(request)
        model = model_from_reference(hook.ref)
        available = can_run(model, hook.signal)
        results = rule_runs.preview_objects(hook) if available else {"objects": []}
    except (ValidationError, ValueError, TypeError) as error:
        return validation_error(error)
    except (OperationalError, TimeoutError):
        return validation_error(ValidationError("Rule search failed or timed out."))
    return JsonResponse({"available": available, **results})


@superuser_required
@require_http_methods(["POST"])
def run(request):
    try:
        data = json.loads(request.body)
        if not isinstance(data, dict) or data.keys() - {"id", "updated"}:
            raise ValidationError("Choose a saved rule.")
        rule = get_object_or_404(Rule, pk=data.get("id"))
        if "updated" in data and data["updated"] != rule.updated.isoformat():
            raise ValidationError("This rule changed. Reopen it before running.")
        rule.full_clean()
        job = rule_runs.launch(rule)
    except (ValidationError, ValueError, TypeError) as error:
        return validation_error(error)
    return JsonResponse({"id": str(job.pk)}, status=202)


@superuser_required
@require_http_methods(["GET"])
def recent_runs(request):
    jobs = rule_runs.runs().order_by("-created_at").only("id", "stdout", "status", "created_at")[:30]
    return JsonResponse({"runs": [rule_runs.progress(job) for job in jobs]})


@superuser_required
@require_http_methods(["GET", "POST"])
def progress(request, run_id):
    job = get_object_or_404(rule_runs.runs(), pk=run_id)
    if request.method == "POST":
        try:
            job = rule_runs.control(job, json.loads(request.body)["action"])
        except (ValidationError, ValueError, TypeError, KeyError, Rule.DoesNotExist) as error:
            return validation_error(error)
    return JsonResponse(rule_runs.progress(job))
