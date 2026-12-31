"""Evaluate saved searches in the daemon and run ordinary Rule actions."""

import logging
from contextlib import contextmanager
from datetime import datetime, timezone

from django.core.exceptions import ValidationError
from django.db import DatabaseError, transaction
from django.db.models import Exists, F, Max, OuterRef, Q
from django.db.models.lookups import IsNull
from django.utils import timezone as django_timezone
from signal_webhooks.settings import webhook_settings

from archivebox.api.models import Rule
from archivebox.api.webhooks import deliver_webhooks
from archivebox.core.models import ArchiveResult, Snapshot
from archivebox.core.smart_folders import RuleQuery
from archivebox.crawls.models import Crawl
from archivebox.misc.util import equivalent_urls
from archivebox.misc.db import sqlite_immediate_transaction_mode
from django_abx_search.pagination.db import preview_query_budget
from archivebox.api.webhook_actions import bulk_tag_action, apply_tags, rendered_crawl_url

logger = logging.getLogger(__name__)


# Rules subscribe to existing events and apply actions to search matches.
# Do not add trigger or filter special cases here. Reuse the lifecycle events
# in webhook_events and implement comparisons in archivebox.search so the
# Library, Smart Folders, autocomplete and Rule previews all agree.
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
        if rule.signal == "BEFORE_CAPTURE":
            from archivebox.search.advanced import result_query

            # Start at the URL index. A join can make SQLite scan every
            # successful result for each queued snapshot. The inner EXISTS
            # keeps all comparisons on one result of one previous snapshot.
            results = ArchiveResult.objects.filter(result_query(rule.query), snapshot_id=OuterRef("pk"))
            # Different logins can see different content at the same URL.
            # SQL NULL = NULL is unknown, so match two unset personas explicitly.
            persona = OuterRef("crawl__persona_id")
            previous = Snapshot.objects.filter(
                Q(crawl__persona_id=persona) | Q(IsNull(persona, True), crawl__persona_id=None),
                url=OuterRef("url"),
                crawl__created_by_id=OuterRef("crawl__created_by_id"),
                permissions=OuterRef("permissions"),
            ).exclude(pk=OuterRef("pk"))
            return candidates.filter(Exists(previous.filter(Exists(results))))
        if rule.signal == "PERIODIC":
            candidates = candidates.exclude(crawl__status="paused").exclude(status=Snapshot.DELETING_STATE)
        candidates = candidates.filter((compiler or RuleQuery()).compile({"query": rule.query}))
        # Look up a candidate's own tags instead of rebuilding a growing list
        # of every tagged snapshot for each batch.
        candidates.query._candidate_row = True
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
    rules = Rule.objects.filter(ref="archivebox.core.models.Snapshot", enabled=True, signal="PERIODIC")
    if not (subscriptions := list(rules)):
        return None
    page = Snapshot.objects.order_by("pk")
    if cursor:
        page = page.filter(pk__gt=cursor)
    ids = active_ids if active_ids is not None else list(page.values_list("pk", flat=True)[:1024])
    if not ids:
        return None
    compiler = RuleQuery()
    pending = {}
    for rule in subscriptions:
        with rule_search(rule):
            matches = matching_snapshots(rule, Snapshot.objects.filter(pk__in=ids), compiler)
            for pk in matches.order_by().values_list("pk", flat=True):
                if (rule.pk, pk) not in seen:
                    pending.setdefault(pk, []).append(rule)
    # Only independent tag writes commute. When rules overlap, preserve the
    # ordered per-event delivery below, including stop_processing.
    if pending:
        single = next(iter(pending.values()))[0]
        if (action := bulk_tag_action(single)) and all(hooks == [single] for hooks in pending.values()):
            keys = list(pending)
            with sqlite_immediate_transaction_mode("default"), transaction.atomic():
                if Rule.objects.filter(pk=single.pk, enabled=True, updated=single.updated).exists():
                    current = matching_snapshots(single, Snapshot.objects.filter(pk__in=keys), compiler)
                    selected_ids = list(current.order_by().values_list("pk", flat=True))
                    if selected_ids:
                        apply_tags(single, action, selected_ids)
                        seen.update((single.pk, pk) for pk in selected_ids)
            return ids[-1] if len(ids) == 1024 else None
    for pk, hooks in pending.items():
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
            deliver_webhooks(item, webhook_settings.SERIALIZER(item), "PERIODIC", subscriptions=selected)
    return ids[-1] if len(ids) == 1024 else None


def new_crawl(snapshot, action, payload):
    original = snapshot.crawl
    tags = original.parse_tag_names(original.tags_str or "")
    if payload["event"] == "TAGGED" and snapshot.depth:
        # Children inherit the crawl tags. Inheritance must not restart the
        # traversal with a fresh depth budget at every discovered link.
        if payload["tag_name"].casefold() in {name.casefold() for name in tags}:
            return {}
    url = rendered_crawl_url(action, payload, snapshot)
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
    depth = action.get("max_depth", original.max_depth)
    # Existing collections store the editable retry script in the database.
    # Its original action omits only_new, but a retry must revisit the seed.
    retry = payload["event"] == "PERIODIC" and action.get("tags") == "retry"
    if "only_new" in action or retry:
        config["ONLY_NEW"] = action.get("only_new", False)
        overrides.pop("ONLY_NEW", None)
    # A depth-positive seed must run to discover new links. Children still
    # use the crawl's ONLY_NEW setting. Skip before creating an empty crawl.
    if (
        not depth
        and overrides.get("ONLY_NEW", config.get("ONLY_NEW", True))
        and Snapshot.objects.filter(url__in=equivalent_urls(url)).exists()
    ):
        return {}
    with transaction.atomic():
        crawl = Crawl.objects.create(
            urls=url,
            created_by_id=original.created_by_id,
            persona_id=original.persona_id,
            folder_id=original.folder_id,
            tags_str=",".join(dict.fromkeys(tags)),
            config=config,
            max_depth=depth,
            label=original.label,
        )
        seed = Snapshot.objects.create(crawl=crawl, url=url, folder_id=snapshot.folder_id, config=overrides, notes=snapshot.notes)
        inherited = snapshot.tags.all()
        # Existing collections already have the periodic Python action saved.
        # Filter here so those scripts also get clean retries without rewrites.
        if retry:
            inherited = inherited.exclude(pk__in=snapshot.retry_tag_ids(tags))
        seed.add_tag_ids(inherited.values_list("pk", flat=True))
    return {"crawl_id": str(crawl.pk), "snapshot_id": str(seed.pk)}
