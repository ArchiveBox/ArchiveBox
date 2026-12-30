"""Ordered Rule actions using native model APIs and Process logs."""

from __future__ import annotations

from django_url_rules.filters import split_filter_patterns
from typing import Any
import json
import logging
import re
import sys
from urllib.parse import urlsplit

import httpx
from django.core.exceptions import ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection
from django.utils import timezone
from signal_webhooks.settings import webhook_settings
from signal_webhooks.utils import truncate

from archivebox.config.common import ArchiveBoxConfig, config_field_metadata, get_config
from archivebox.plugins.discovery import get_enabled_plugins, get_plugin_catalog
from archivebox.plugins.selection import format_plugin_selection, parse_plugin_selection

logger = logging.getLogger(__name__)

CAPTURE_ACTIONS = {"disable_plugins", "enable_plugins", "config_overrides", "max_depth"}
SNAPSHOT_ACTIONS = {"seal_snapshot", "new_crawl", "add_tags", "remove_tags", "folder", "permissions"}
ACTION_TYPES = CAPTURE_ACTIONS | SNAPSHOT_ACTIONS | {"search", "http_request", "python", "shell"}


def configurable_fields():
    return {
        key: metadata
        for key, metadata in config_field_metadata().items()
        if metadata["scope"] == "crawl_frozen" and not metadata["sensitive"] and key not in ArchiveBoxConfig.computed_config_keys
    }


def validate_actions(hook):
    """Validate saved JSON against the installed plugins and config schemas."""
    from archivebox.core.models import Folder

    if not isinstance(hook.actions, list) or len(hook.actions) > 100:
        raise ValidationError({"actions": "Use an ordered list of at most 100 actions."})
    for index, action in enumerate(hook.actions, 1):
        try:
            # Peers can run different versions. Each handler reads only its
            # own fields, leaving other versions' options intact on save.
            if not isinstance(action, dict) or action.get("type") not in ACTION_TYPES:
                raise ValueError("Choose a supported action.")
            kind = action["type"]
            snapshot = hook.ref == "archivebox.core.models.Snapshot"
            result = hook.ref == "archivebox.core.models.ArchiveResult"
            crawl = hook.ref == "archivebox.crawls.models.Crawl"
            if kind in CAPTURE_ACTIONS and not (snapshot or crawl):
                raise ValueError("Capture settings apply to Snapshot or Crawl.")
            if kind in SNAPSHOT_ACTIONS and not snapshot and not (result and kind == "new_crawl"):
                raise ValueError("This action requires a Snapshot.")
            if kind in CAPTURE_ACTIONS | SNAPSHOT_ACTIONS and hook.signal == "DELETE":
                raise ValueError("A deleted object cannot be modified.")
            if kind == "search":
                # Validate the same expression as the search UI. New filters belong
                # in archivebox.search, including their autocomplete definitions.
                from archivebox.core.smart_folders import RuleQuery

                if index != 1 or len(hook.actions) == 1:
                    raise ValueError("Place the search before the actions.")
                if (result and hook.signal in {"CREATE", "UPDATE", "CAPTURE_COMPLETED"}) or (snapshot and hook.signal == "BEFORE_CAPTURE"):
                    from archivebox.search.advanced import result_query

                    result_query(action.get("query") or "")
                    continue
                if not snapshot or hook.signal not in {"UPDATE", "CAPTURE_COMPLETED", "PERIODIC"}:
                    raise ValueError("Choose Before capture, Updated, Capture completed or Periodic for snapshots.")
                RuleQuery(validate=True).compile({"query": action.get("query")})
            elif kind in {"enable_plugins", "disable_plugins"}:
                names = action.get(kind)
                catalog = get_plugin_catalog()
                if not isinstance(names, list) or not names or any(not isinstance(name, str) or name not in catalog for name in names):
                    raise ValueError("Select installed plugins by their exact name.")
            elif kind == "config_overrides":
                overrides = action.get(kind)
                if not isinstance(overrides, dict) or not overrides:
                    raise ValueError("Choose at least one configuration setting.")
                fields = configurable_fields()
                invalid = overrides.keys() - fields.keys()
                if invalid:
                    raise ValueError(f"Unknown or non-capture settings: {', '.join(sorted(invalid))}.")
                if not isinstance(action.get("append", False), bool):
                    raise ValueError("Append must be a boolean.")
                if action.get("append"):
                    for key, value in overrides.items():
                        if not fields[key]["schema"].get("x-append"):
                            raise ValueError(f"{key} does not support appending lines.")
                        if not isinstance(value, str) or not value.strip():
                            raise ValueError(f"Enter a value to append to {key}.")
                resolved = get_config(overrides=overrides, include_machine=False).model_dump(mode="json")
                action[kind] = {key: resolved[key] for key in overrides}
                if "PLUGINS" in overrides:
                    if any(name not in get_plugin_catalog() for name in (parse_plugin_selection(overrides["PLUGINS"]) or ())):
                        raise ValueError("PLUGINS must contain installed plugin names.")
            elif kind == "new_crawl":
                if "url" in action and (not isinstance(action["url"], str) or not action["url"].strip()):
                    raise ValueError("Enter a crawl URL or an event field.")
                if "max_depth" in action and (type(action["max_depth"]) is not int or not 0 <= action["max_depth"] <= 4):
                    raise ValueError("Choose a Crawl depth from 0 to 4.")
                if "only_new" in action and not isinstance(action["only_new"], bool):
                    raise ValueError("Only new URLs must be a boolean.")
                if "tags" in action and (
                    not isinstance(action["tags"], str) or any(len(name.strip()) > 100 for name in action["tags"].split(","))
                ):
                    raise ValueError("Enter comma-separated tags, at most 100 characters each.")
            elif kind == "max_depth":
                depth = action.get(kind)
                if not crawl or not isinstance(depth, int) or isinstance(depth, bool) or not 0 <= depth <= 4:
                    raise ValueError("Choose a Crawl depth from 0 to 4.")
            elif kind in {"add_tags", "remove_tags"}:
                value = action.get(kind)
                if not isinstance(value, str) or not value.strip() or any(len(name.strip()) > 100 for name in value.split(",")):
                    raise ValueError("Enter comma-separated tags, at most 100 characters each.")
            elif kind == "permissions" and action.get(kind) not in {"private", "unlisted", "public"}:
                raise ValueError("Choose private, unlisted, or public.")
            elif kind == "folder" and action.get("folder_id"):
                if not Folder.objects.destinations().filter(pk=action["folder_id"]).exists():
                    raise ValueError("Choose a regular folder or a folder with children.")
            elif kind in {"python", "shell"}:
                value = action.get("code" if kind == "python" else "command")
                if not isinstance(value, str) or not value.strip():
                    raise ValueError("Enter code to execute.")
                if kind == "python":
                    compile(value, "<rule>", "exec")
            elif kind == "http_request":
                endpoint = action.get("endpoint", "")
                if not isinstance(endpoint, str) or not endpoint:
                    raise ValueError("Enter a request URL.")
                relative = endpoint.startswith("/api/")
                if not relative and (urlsplit(endpoint).scheme not in {"http", "https"} or not urlsplit(endpoint).netloc):
                    raise ValueError("Use an HTTP(S) URL or an ArchiveBox /api/ path.")
                if action.get("method", "POST") not in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}:
                    raise ValueError("Choose a valid HTTP method.")
                headers = action.get("headers", {})
                if not isinstance(headers, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in headers.items()):
                    raise ValueError("HTTP headers must map names to strings.")
        except (ValueError, TypeError, SyntaxError, ValidationError) as error:
            raise ValidationError({"actions": f"Action {index}: {error}"}) from error


def _render(value, payload):
    """Substitute event fields only; scripts receive JSON instead of interpolation."""
    if isinstance(value, dict):
        return {key: _render(item, payload) for key, item in value.items()}
    if isinstance(value, list):
        return [_render(item, payload) for item in value]
    if not isinstance(value, str):
        return value

    def resolve(match):
        path = match.group(1).split(".")
        current = payload
        if path[0] in {"object", "event"} and len(path) > 1:
            path = path[1:]
        for key in path:
            if not isinstance(current, dict) or key not in current:
                raise ValueError(f"Unknown event field: {match.group(1)}")
            current = current[key]
        return current

    pattern = r"{{\s*([A-Za-z_][\w.]*)\s*}}"
    if match := re.fullmatch(pattern, value):
        return resolve(match)
    return re.sub(pattern, lambda match: str(resolve(match)), value)


def _apply_capture_action(action, instance):
    from archivebox.core.models import Snapshot

    is_snapshot = isinstance(instance, Snapshot)
    # Membership may change after a capture. Updating that capture's frozen
    # settings would imply the saved bytes were produced with different options.
    if is_snapshot and (instance.status not in Snapshot.RUNNABLE_STATES or instance.archiveresult_set.exists()):
        raise ValueError("Capture settings can only change before this snapshot starts capturing.")
    crawl = instance.crawl if is_snapshot else instance
    config = dict(instance.config or {})
    kind = action["type"]
    if kind == "max_depth":
        if isinstance(instance, Snapshot):
            raise ValueError("Maximum depth belongs to a crawl.")
        instance.max_depth = action[kind]
        instance.save(update_fields=["max_depth", "modified_at"])
        return {"max_depth": instance.max_depth}
    if kind == "config_overrides":
        for key, value in action[kind].items():
            if action.get("append"):
                # A snapshot can inherit its list from the crawl. Keep that
                # order and avoid duplicates when a queued rule runs again.
                existing = config.get(key, (crawl.config or {}).get(key, ArchiveBoxConfig.model_fields[key].default))
                lines = split_filter_patterns(existing) + split_filter_patterns(value)
                value = "\n".join(dict.fromkeys(lines))
            config[key] = value
    else:
        effective = get_config(crawl=crawl, snapshot=instance if is_snapshot else None, overrides=config)
        selected = parse_plugin_selection(effective.PLUGINS)
        names = set(get_enabled_plugins(config=effective) if selected is None else selected)
        if kind == "enable_plugins":
            names.update(action[kind])
        else:
            names.difference_update(action[kind])
        config["PLUGINS"] = format_plugin_selection(sorted(names))
    instance.config = config
    instance.save(update_fields=["config", "modified_at"])
    return {"config": {key: config[key] for key in (action.get("config_overrides") or {"PLUGINS": None})}}


def _apply_model_action(action, instance, hook, payload):
    from archivebox.core.models import ArchiveResult, Folder, Snapshot, Tag

    kind = action["type"]
    if kind == "seal_snapshot":
        from django.db import transaction

        with transaction.atomic():
            if instance.status != Snapshot.StatusChoices.STARTED or not instance.seal():
                raise ValueError("Snapshot is no longer running.")
            # A revoked lease can no longer publish a terminal result. Leave
            # finished outputs intact and close only unfinished attempts.
            instance.archiveresult_set.filter(status=ArchiveResult.StatusChoices.STARTED).update(
                status=ArchiveResult.StatusChoices.FAILED,
                end_ts=instance.modified_at,
                modified_at=instance.modified_at,
            )
        return {"status": instance.status}
    if kind == "new_crawl":
        from archivebox.api.snapshot_rules import new_crawl

        snapshot = instance.snapshot if isinstance(instance, ArchiveResult) else instance
        return new_crawl(snapshot, action, payload)
    if kind in CAPTURE_ACTIONS:
        return _apply_capture_action(action, instance)
    if kind == "add_tags":
        tags = [
            Tag.get_or_create_by_name(name.strip(), defaults={"created_by_id": hook.created_by_id})[0]
            for name in action[kind].split(",")
            if name.strip()
        ]
        instance.add_tag_ids([tag.pk for tag in tags])
        return {kind: [tag.name for tag in tags]}
    if kind == "remove_tags":
        names = [name.strip() for name in action[kind].split(",") if name.strip()]
        tags = [tag for tag in instance.tags.all() if tag.name.casefold() in {name.casefold() for name in names}]
        instance.remove_tag_ids([tag.pk for tag in tags])
        return {kind: [tag.name for tag in tags]}
    if kind == "folder":
        Folder.move_snapshots(Snapshot.objects.filter(pk=instance.pk), action.get("folder_id"))
        instance.refresh_from_db()
        return {"folder_id": str(instance.folder_id) if instance.folder_id else None}
    if kind == "permissions":
        instance.config = {**(instance.config or {}), "PERMISSIONS": action[kind]}
        instance.save(update_fields=["config", "modified_at"])
        return {kind: action[kind]}
    raise ValueError(f"Unknown action: {kind}")


def rendered_crawl_url(action, payload, snapshot):
    from archivebox.misc.util import validate_url

    url = _render(action["url"], payload) if "url" in action else snapshot.url
    if not isinstance(url, str):
        raise ValueError("The crawl URL must be text.")
    return validate_url(url)


def rendered_request(action, payload) -> dict[str, Any]:
    """Resolve the same event fields for Preview and delivery, before adding authentication."""
    method = action.get("method", "POST")
    body = _render(action.get("body"), payload)
    if body is None and method not in {"GET", "HEAD", "OPTIONS"}:
        body = payload
    return dict(
        type="http_request",
        method=method,
        endpoint=str(_render(action["endpoint"], payload)),
        headers=_render(action.get("headers", {}), payload),
        body=body,
    )


def _request(action, hook, payload):
    from archivebox.core.routes_util import get_api_base_url
    from django_model_workers.claims import lifecycle_locks_held

    request = rendered_request(action, payload)
    endpoint = request["endpoint"]
    self_request = action["endpoint"].startswith("/api/")
    method = request["method"]
    if self_request and method not in {"GET", "HEAD", "OPTIONS"} and lifecycle_locks_held():
        # Blocking preparation cannot wait for an HTTP request which itself
        # needs this crawl's lock. Fail explicitly instead of hanging until the
        # HTTP timeout or releasing capture ownership. Native actions can still
        # change preparation settings; post-event HTTP runs after lock release.
        raise ValueError(
            "A blocking rule cannot call a mutating ArchiveBox API while a lifecycle lock is held. Use a native action or a post-capture event.",
        )
    if self_request:
        base = get_api_base_url()
        if not base:
            raise ValueError("Configure BASE_URL before calling the ArchiveBox API.")
        endpoint = base.rstrip("/") + endpoint
    headers = {**hook.default_headers(), **request["headers"]}
    if self_request:
        from django.core import signing

        # Carry only server-signed provenance across the HTTP boundary. The
        # receiving API still requires normal authentication; external requests
        # never receive a marker that could suppress this server's webhooks.
        headers = {key: value for key, value in headers.items() if key.lower() != "x-archivebox-webhook"}
        headers["X-ArchiveBox-Webhook"] = signing.dumps({"webhook_id": str(hook.pk)}, salt="archivebox.webhook-action")
    # Use the existing encrypted token; never silently create a root API key.
    body = request["body"]
    with httpx.Client(timeout=webhook_settings.TIMEOUT, follow_redirects=False) as client:
        response = client.request(method, endpoint, headers=headers, json=body)
    if response.is_error:
        raise RuntimeError(f"HTTP {response.status_code}: {truncate(response.text)}")
    response.raise_for_status()
    return {"status_code": response.status_code, "body": truncate(response.text) if hook.keep_last_response else ""}


def execute_actions(hook, instance, signal, payload) -> bool:
    """Run a sequence outside transactions and retain each result in Process."""
    from archivebox.config import CONSTANTS
    from archivebox.machine.models import Machine, Process

    if connection.in_atomic_block:
        raise RuntimeError("Rule actions must run after commit, outside database transactions.")
    success = True
    last_process = None
    # The search already selected the snapshot. Only executed actions
    # receive a Process log and a position in the editor.
    actions = hook.actions[1:] if hook.query else hook.actions
    index = 0
    for index, action in enumerate(actions, 1):
        kind = action["type"]
        process = Process(
            machine=Machine.current(),
            parent=Process.current_readonly(),
            # Native rule actions run in this worker. Only script actions
            # launch a hook process with its own environment and timeout.
            process_type=Process.TypeChoices.HOOK if kind in {"python", "shell"} else Process.TypeChoices.WORKER,
            worker_type="rule",
            timeout=int(webhook_settings.TIMEOUT),
            started_at=timezone.now(),
            cmd=["rule", str(hook.pk), str(index), kind],
            env={
                "ARCHIVEBOX_RULE_ID": str(hook.pk),
                "ARCHIVEBOX_OBJECT_ID": str(payload["id"]),
                "ARCHIVEBOX_OBJECT_TYPE": payload["object_type"],
                "ARCHIVEBOX_EVENT": signal,
            },
        )
        process.pwd = str(CONSTANTS.LOGS_DIR / "rules" / str(process.pk))
        process.save()
        process.ensure_log_files()
        last_process = process
        try:
            if index == 1:
                validate_actions(hook)
            if kind in {"python", "shell"}:
                # Positional args are argv, never interpolated into source. Additional
                # membership metadata has declared order rather than dict iteration.
                arguments = [str(payload["id"]), str(payload["object_type"]), signal]
                if "folder_id" in payload:
                    arguments.append(str(payload["folder_id"]))
                process.cmd = (
                    [sys.executable, "-c", action["code"]] if kind == "python" else ["bash", "-c", action["command"], "webhook"]
                ) + arguments
                process.save(update_fields=["cmd", "modified_at"])
                process.launch(cwd=str(CONSTANTS.DATA_DIR), stdin=json.dumps(payload, cls=DjangoJSONEncoder).encode())
                if process.exit_code:
                    raise RuntimeError(f"{kind} exited with status {process.exit_code}")
            else:
                process.mark_running()
                result = _request(action, hook, payload) if kind == "http_request" else _apply_model_action(action, instance, hook, payload)
                process.stdout = json.dumps(result, cls=DjangoJSONEncoder, indent=2)
                if stdout_path := process.stdout_file:
                    stdout_path.write_text(process.stdout + "\n")
                process.save(update_fields=["stdout", "started_at", "modified_at"])
                process.mark_exited()
        except Exception as error:
            success = False
            # Root logging already writes logs/errors.log, which is listed by the
            # admin log view. Full output remains on the linked Process admin row.
            message = f"{type(error).__name__}: {error}"
            if hook.auth_token:
                message = message.replace(hook.auth_token, "[REDACTED]")
            process.stderr = (process.stderr + "\n" + message).strip()
            if stderr_path := process.stderr_file:
                stderr_path.write_text(process.stderr + "\n")
            process.save(update_fields=["stderr", "modified_at"])
            process.mark_exited(exit_code=process.exit_code or 1)
            logger.error(
                "Rule %s (%s) action %s %s failed: %s; /admin/machine/process/%s/change/",
                hook.pk,
                hook.name,
                index,
                kind,
                message,
                process.pk,
            )
            if hook.stop_on_failure:
                break
    field = "last_success" if success else "last_failure"
    now = timezone.now()
    response = (
        f"{'Completed' if success else 'Failed'} · {index} / {len(actions)} actions · /admin/machine/process/{last_process.pk}/change/"
        if last_process
        else "No actions"
    )
    type(hook).objects.filter(pk=hook.pk).update(**{field: now, "last_response": response})
    setattr(hook, field, now)
    hook.last_response = response
    return success


def bulk_tag_action(rule):
    # Mixed sequences, script arguments and stop conditions need per-event delivery.
    actions = rule.actions[1:] if rule.query else rule.actions
    if len(actions) == 1 and actions[0]["type"] in {"add_tags", "remove_tags"}:
        return actions[0]
    return None


def apply_tags(rule, action, ids):
    """Write one batch using the same tag normalization and recursion guard as a single action."""
    from archivebox.core.models import SnapshotTag, Tag
    from archivebox.api.webhook_events import executing_webhook
    from django.db.models import F

    token = executing_webhook.set(True)
    try:
        kind = action["type"]
        names = [name.strip() for name in action[kind].split(",") if name.strip()]
        if kind == "add_tags":
            for name in names:
                tag, _ = Tag.get_or_create_by_name(name, defaults={"created_by_id": rule.created_by_id})
                SnapshotTag.objects.bulk_create(
                    [SnapshotTag(snapshot_id=pk, tag_id=tag.pk) for pk in ids],
                    ignore_conflicts=True,
                    batch_size=1000,
                )
        else:
            links = SnapshotTag.objects.filter(snapshot_id__in=ids)
            wanted = {name.casefold() for name in names}
            tag_ids = [
                pk for pk, name in Tag.objects.filter(pk__in=links.values("tag_id")).values_list("pk", "name") if name.casefold() in wanted
            ]
            SnapshotTag.remove_links(links.filter(tag_id__in=tag_ids), tag_ids)
        now = timezone.now()
        type(rule).objects.filter(pk=rule.pk).update(
            num_uses_succeeded=F("num_uses_succeeded") + len(ids),
            modified_at=now,
            last_success=now,
            last_response=f"{kind} · {len(ids)} snapshots",
        )
    finally:
        executing_webhook.reset(token)
