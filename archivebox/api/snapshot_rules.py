"""Evaluate saved searches in the daemon and run ordinary Rule actions."""

import logging
import threading
from contextlib import contextmanager
from datetime import timedelta

from django.db import connections, transaction
from django.db.models import Exists, OuterRef, Q
from django.db.models.functions import Coalesce
from django.utils import timezone
from signal_webhooks.settings import webhook_settings

from archivebox.api.models import Rule
from archivebox.api.webhooks import deliver_webhooks
from archivebox.core.models import ArchiveResult, Snapshot
from archivebox.core.smart_folders import RuleQuery
from archivebox.crawls.models import Crawl
from archivebox.misc.util import validate_url

logger = logging.getLogger(__name__)


def matching_snapshots(rule, candidates):
    matches = candidates.filter(RuleQuery().compile({"query": rule.query})) if rule.query else candidates
    if rule.signal == "CAPTURE_COMPLETED" and rule.ref == "archivebox.core.models.Snapshot":
        matches = matches.filter(status=Snapshot.StatusChoices.SEALED, retry_at=None)
    if rule.inactive_days:
        matches = matches.exclude(crawl__status="paused").exclude(status=Snapshot.DELETING_STATE)
        cutoff = timezone.now() - timedelta(days=rule.inactive_days)
        if rule.signal == "CAPTURE_COMPLETED":
            # Cleanup records downloaded_at at completion. Older imports and
            # aborted captures can have only the terminal modification time.
            return matches.alias(completed=Coalesce("downloaded_at", "modified_at")).filter(completed__lte=cutoff)
        recent = ArchiveResult.objects.filter(snapshot_id=OuterRef("pk")).filter(
            Q(modified_at__gt=cutoff) | Q(start_ts__gt=cutoff) | Q(end_ts__gt=cutoff) | Q(process__modified_at__gt=cutoff),
        )
        # Renewing a worker lease does not mean an output changed.
        matches = matches.filter(~Exists(recent), modified_at__lte=cutoff)
    return matches


def outputs_idle(snapshot, days):
    # A running hook may still be writing a large file before its first
    # result. Only inspect the disk after the cheaper database checks pass.
    if not days or snapshot.status != Snapshot.StatusChoices.STARTED:
        return True
    cutoff = (timezone.now() - timedelta(days=days)).timestamp()

    def unavailable(error):
        raise error

    try:
        root = snapshot.output_dir
        try:
            root.stat()
        except FileNotFoundError:
            return True
        for directory, _, files in root.walk(on_error=unavailable):
            if directory.stat().st_mtime > cutoff or any((directory / name).lstat().st_mtime > cutoff for name in files):
                return False
    except OSError:
        # An unavailable archive mount is not evidence of inactivity.
        logger.warning("Could not inspect outputs for snapshot %s", snapshot.pk, exc_info=True)
        return False
    return True


def tick(cursor=None, *, stop=None):
    rules = list(Rule.objects.filter(ref="archivebox.core.models.Snapshot", enabled=True, inactive_days__gt=0))
    if not rules:
        return None
    # Bound even a broad search on a multi-million-row collection. Seek
    # by primary key and release the SQL cursor before dispatching actions.
    page = Snapshot.objects.order_by("pk")
    if cursor:
        page = page.filter(pk__gt=cursor)
    ids = list(page.values_list("pk", flat=True)[:1024])
    if not ids:
        return None
    claims = Rule.matched_snapshots.through.objects
    # Deliver matching rules for the same event in their normal order so
    # stop_processing also covers delayed deliveries across daemon restarts.
    groups = {}
    for rule in rules:
        groups.setdefault((rule.signal, rule.inactive_days), []).append(rule)
    for (signal, days), subscriptions in groups.items():
        pending = {}
        for rule in subscriptions:
            prior = claims.filter(rule_id=rule.pk, snapshot_id=OuterRef("pk"))
            matches = matching_snapshots(rule, Snapshot.objects.filter(~Exists(prior), pk__in=ids))
            for pk in matches.order_by().values_list("pk", flat=True):
                pending.setdefault(pk, []).append(rule)
        for pk, hooks in pending.items():
            if stop and stop.is_set():
                return None
            item = Snapshot.objects.select_related("crawl").defer("crawl__urls").filter(pk=pk).first()
            if not item or not outputs_idle(item, days):
                continue
            # A file scan can take time. Recheck both the trigger and the
            # ownership token before claiming any side effects.
            current = Snapshot.objects.filter(pk=pk, modified_at=item.modified_at, retry_at=item.retry_at)
            selected = []
            for rule in hooks:
                if not matching_snapshots(rule, current).exists():
                    continue
                if not Rule.objects.filter(pk=rule.pk, enabled=True, modified_at=rule.modified_at).exists():
                    continue
                # An external action can succeed and then lose its response.
                # Claim before dispatch rather than replaying it on restart.
                if claims.get_or_create(rule_id=rule.pk, snapshot_id=pk)[1]:
                    selected.append(rule)
            if selected:
                deliver_webhooks(item, webhook_settings.SERIALIZER(item), signal, subscriptions=selected)
    return ids[-1] if len(ids) == 1024 else None


@contextmanager
def run_delayed_rules(*, enabled=True):
    # A single crawl can occupy the scheduler for days. Check inactivity
    # independently so that the capture being watched cannot block cleanup.
    if not enabled:
        yield
        return
    stop = threading.Event()

    def check_rules():
        cursor = None
        while not stop.is_set():
            try:
                cursor = tick(cursor, stop=stop)
            except Exception:
                logger.exception("Could not check delayed snapshot rules")
            finally:
                connections.close_all()
            if stop.wait(10 if cursor else 60):
                return

    worker = threading.Thread(target=check_rules, name="snapshot-rules", daemon=True)
    worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join()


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
        seed = Snapshot.objects.create(crawl=crawl, url=url, folder_id=snapshot.folder_id, config=overrides)
        seed.add_tag_ids(snapshot.tags.values_list("pk", flat=True))
    return {"crawl_id": str(crawl.pk), "snapshot_id": str(seed.pk)}
