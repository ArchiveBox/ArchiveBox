"""Evaluate saved searches in the daemon and run ordinary Rule actions."""

import logging
import regex
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import lru_cache

from django.core.exceptions import ValidationError
from django.db import DatabaseError, DataError, connection, models, transaction
from django.db.models import Exists, F, Max, OuterRef, Q, Subquery, TextField, Value
from django.utils import timezone as django_timezone
from django.db.models.fields.json import KT
from django.db.models.functions import Cast, Coalesce
from signal_webhooks.settings import webhook_settings

from archivebox.api.models import Rule
from archivebox.api.webhooks import deliver_webhooks
from archivebox.core.models import ArchiveResult, Snapshot
from archivebox.core.smart_folders import RuleQuery, model_fields
from archivebox.crawls.models import Crawl
from archivebox.machine.models import Process
from archivebox.misc.util import validate_url
from archivebox.misc.db import preview_query_budget, sqlite_immediate_transaction_mode
from archivebox.api.webhook_actions import bulk_tag_action, apply_tags

logger = logging.getLogger(__name__)


class SnapshotRuleQuery(RuleQuery):
    """Restrict process log and regular expression searches to admin rules."""

    def advanced_term(self, field, lookup, text, stack):
        if lookup not in {"regex", "iregex"}:
            return super().advanced_term(field, lookup, text, stack)
        return self.regex_term(field, lookup, text, connection.vendor)

    @staticmethod
    @lru_cache(maxsize=1)
    def string_fields():
        # Keep the normal search allowlist. Process text is available only to
        # rule administrators, without following links to the machine or user.
        fields = dict(model_fields())
        for field in Process._meta.concrete_fields:
            if isinstance(field, (models.CharField, models.TextField)):
                fields[f"archiveresult__process__{field.name}"] = (field, True)
        return fields

    # Reuse the unbound predicate across deliveries. OuterRef binds it to
    # each snapshot at execution and edits naturally use a different key.
    @staticmethod
    @lru_cache(maxsize=128)
    def regex_term(field, lookup, text, vendor):
        fields = SnapshotRuleQuery.string_fields()
        filters = {}
        # Prefer real field paths. For plugin-scoped searches, resolve the
        # remaining path against exactly the same fields as unscoped searches.
        if field.startswith("archiveresult__") and field not in fields:
            _, plugin, *parts = field.split("__")
            if parts and not isinstance(fields.get(f"archiveresult__{plugin}", (None,))[0], models.JSONField):
                filters["plugin"] = plugin
                # One plugin can publish several results. Match the optional
                # hook and status on the same row as the requested field.
                if len(parts) >= 3 and parts[0].startswith("on_"):
                    filters["hook_name__iexact"] = "__".join(parts[:2])
                    parts = parts[2:]
                if parts[0] in ArchiveResult.StatusChoices.values:
                    filters["status"] = parts.pop(0)
                field = "archiveresult__" + "__".join(parts)

        parent, _, key = field.rpartition("__")
        descriptor, multi = fields.get(field, (None, False))
        json_key = descriptor is None and key and isinstance(fields.get(parent, (None,))[0], models.JSONField)
        if json_key:
            multi = fields[parent][1]
        elif not isinstance(descriptor, (models.CharField, models.TextField)):
            raise ValidationError("Choose a text field or a JSON key.")
        try:
            # The two databases use different regex dialects. Check the
            # selected engine before a rule can be saved and break delivery.
            if vendor == "postgresql":
                with transaction.atomic(), connection.cursor() as cursor:
                    cursor.execute("SELECT '' ~ %s", [text])
            else:
                regex.compile(text)
        except (regex.error, OverflowError, DataError) as error:
            raise ValidationError(f"Invalid regular expression: {error}") from error

        def comparison(path):
            if vendor == "sqlite":
                return Q(
                    models.Func(
                        path,
                        Value(text),
                        Value(lookup == "iregex"),
                        function="archivebox_rule_regex",
                        output_field=models.BooleanField(),
                    ),
                )
            return Q(**{f"{path}__{lookup}": text})

        if not multi and not json_key:
            return comparison(field)
        # Independent relation filters can match different rows. Keep the plugin,
        # optional status and comparison together in one correlated subquery.
        if field.startswith("archiveresult__"):
            matches = ArchiveResult.objects.filter(snapshot_id=OuterRef("pk"), **filters)
            field = field.removeprefix("archiveresult__")
        else:
            matches = Snapshot.objects.filter(pk=OuterRef("pk"))
        if json_key:
            # SQLite may return an integer for a JSON key. REGEXP needs text.
            matches = matches.alias(_value=Cast(KT(field), TextField()))
            field = "_value"
        matches = matches.filter(comparison(field))
        if vendor != "postgresql":
            return Q(Exists(matches))
        # Under OR, PostgreSQL can turn EXISTS into a hash of every matching
        # result in the collection. A scalar LIMIT keeps the lookup per snapshot.
        hits = matches.order_by().annotate(hit=Value(True))
        return Q(Coalesce(Subquery(hits.values("hit")[:1]), False))


@contextmanager
def rule_search(rule):
    # One invalid saved predicate must not suppress unrelated subscriptions.
    try:
        with preview_query_budget("default", 8000):
            yield
    except (ValidationError, DatabaseError, TimeoutError, ValueError) as error:
        logger.warning("Rule %s search failed: %s", rule.pk, error)
        Rule.objects.filter(pk=rule.pk).update(
            last_failure=django_timezone.now(),
            num_uses_failed=F("num_uses_failed") + 1,
            last_response=str(error)[:512],
        )


def matching_snapshots(rule, candidates, compiler=None):
    if rule.signal == "CAPTURE_COMPLETED" and rule.ref == "archivebox.core.models.Snapshot":
        candidates = candidates.filter(status=Snapshot.StatusChoices.SEALED, retry_at=None)
    if rule.query:
        if rule.actions[0].get("periodic"):
            candidates = candidates.exclude(crawl__status="paused").exclude(status=Snapshot.DELETING_STATE)
        candidates = candidates.filter((compiler or SnapshotRuleQuery()).compile({"query": rule.query}))
        # Look up a candidate's own tags instead of rebuilding a growing list
        # of every tagged snapshot for each batch.
        candidates.query._archivebox_candidate_row = True
    return candidates


def outputs_idle(snapshot):
    # A hook can be writing its first output without having reported a
    # result. Inspect the filesystem only for candidates about to be sealed.
    def unavailable(error):
        raise error

    try:
        root = snapshot.output_dir
        latest = snapshot.archiveresult_set.aggregate(last=Max("process__modified_at"))["last"] or snapshot.modified_at
        try:
            root.stat()
        except FileNotFoundError:
            from archivebox.config import CONSTANTS

            CONSTANTS.ARCHIVE_DIR.stat()
        else:
            for directory, _, files in root.walk(on_error=unavailable):
                latest = max(latest, datetime.fromtimestamp(directory.stat().st_mtime, timezone.utc))
                for name in files:
                    latest = max(latest, datetime.fromtimestamp((directory / name).lstat().st_mtime, timezone.utc))
    except OSError:
        logger.warning("Could not inspect outputs for snapshot %s", snapshot.pk, exc_info=True)
        return False
    if latest <= snapshot.modified_at:
        return True
    # Record observed activity once so the same date predicate governs
    # eligibility on the next pass even if the hook never reports again.
    Snapshot.objects.filter(pk=snapshot.pk, modified_at=snapshot.modified_at, retry_at=snapshot.retry_at).update(modified_at=latest)
    return False


def tick(seen, cursor=None, *, active_ids=None):
    """Check one page on the scheduler's maintenance pass, or just its active tasks."""
    rules = Rule.objects.filter(ref="archivebox.core.models.Snapshot", enabled=True, actions__0__periodic=True)
    if active_ids is not None:
        rules = rules.filter(signal="UPDATE")
    if not (subscriptions := list(rules)):
        return None
    page = Snapshot.objects.order_by("pk")
    if cursor:
        page = page.filter(pk__gt=cursor)
    ids = active_ids if active_ids is not None else list(page.values_list("pk", flat=True)[:1024])
    if not ids:
        return None
    compiler = SnapshotRuleQuery()
    pending = {}
    for rule in subscriptions:
        with rule_search(rule):
            matches = matching_snapshots(rule, Snapshot.objects.filter(pk__in=ids), compiler)
            for pk in matches.order_by().values_list("pk", flat=True):
                if (rule.pk, pk) not in seen:
                    pending.setdefault((pk, rule.signal), []).append(rule)
    # Only independent tag writes commute. When rules overlap, preserve the
    # ordered per-event delivery below, including stop_processing.
    if pending:
        single = next(iter(pending.values()))[0]
        if (action := bulk_tag_action(single)) and all(hooks == [single] for hooks in pending.values()):
            keys = [pk for pk, _ in pending]
            with sqlite_immediate_transaction_mode("default"), transaction.atomic():
                if Rule.objects.filter(pk=single.pk, enabled=True, updated=single.updated).exists():
                    current = matching_snapshots(single, Snapshot.objects.filter(pk__in=keys), compiler)
                    selected_ids = list(current.order_by().values_list("pk", flat=True))
                    if selected_ids:
                        apply_tags(single, action, selected_ids)
                        seen.update((single.pk, pk) for pk in selected_ids)
            return ids[-1] if len(ids) == 1024 else None
    for (pk, signal), hooks in pending.items():
        item = Snapshot.objects.select_related("crawl").defer("crawl__urls").filter(pk=pk).first()
        if not item:
            continue
        if item.status == Snapshot.StatusChoices.STARTED and any(a["type"] == "seal_snapshot" for h in hooks for a in h.actions):
            if not outputs_idle(item):
                continue
        # Recheck the lease and the search after filesystem work. Keep
        # delivery state only for this runner, including stop_processing.
        current = Snapshot.objects.filter(pk=pk, modified_at=item.modified_at, retry_at=item.retry_at)
        selected = [
            rule
            for rule in hooks
            if matching_snapshots(rule, current, compiler).exists()
            # A delivery increments health stats and advances modified_at.
            # WebhookBase.updated tracks saves by the editor independently.
            and Rule.objects.filter(pk=rule.pk, enabled=True, updated=rule.updated).exists()
        ]
        if selected:
            seen.update((rule.pk, pk) for rule in selected)
            deliver_webhooks(item, webhook_settings.SERIALIZER(item), signal, subscriptions=selected)
    return ids[-1] if len(ids) == 1024 else None


def new_crawl(snapshot, action, payload):
    original = snapshot.crawl
    tags = original.parse_tag_names(original.tags_str or "")
    if payload["event"] == "TAGGED" and snapshot.depth:
        # Children inherit the crawl tags. Inheritance must not restart the
        # traversal with a fresh depth budget at every discovered link.
        if payload["tag_name"].casefold() in {name.casefold() for name in tags}:
            return {}
    url = validate_url(snapshot.url)
    if (
        snapshot.status == Snapshot.DELETING_STATE
        or Snapshot.is_archivebox_internal_url(url)
        or not original.url_passes_filters(url, snapshot=snapshot)
    ):
        raise ValueError("This URL cannot be archived.")
    tags.extend(original.parse_tag_names(action.get("tags", "")))
    config = dict(original.config or {})
    overrides = dict(snapshot.config or {})
    overrides.pop("RETRY_PLUGINS", None)
    if "only_new" in action:
        config["ONLY_NEW"] = action["only_new"]
        overrides.pop("ONLY_NEW", None)
    with transaction.atomic():
        crawl = Crawl.objects.create(
            urls=url,
            created_by_id=original.created_by_id,
            persona_id=original.persona_id,
            folder_id=original.folder_id,
            tags_str=",".join(dict.fromkeys(tags)),
            config=config,
            max_depth=action.get("max_depth", original.max_depth),
            label=original.label,
        )
        # The chosen seed already exists. ONLY_NEW still applies to links
        # discovered by this crawl, just as it does for scheduled discovery.
        seed = Snapshot.objects.create(crawl=crawl, url=url, folder_id=snapshot.folder_id, config=overrides, notes=snapshot.notes)
        seed.add_tag_ids(snapshot.tags.values_list("pk", flat=True))
    return {"crawl_id": str(crawl.pk), "snapshot_id": str(seed.pk)}
