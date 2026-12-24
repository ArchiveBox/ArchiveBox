"""Install editable rules once in new and existing collections."""

from uuid import NAMESPACE_URL, uuid5

from django.db import migrations


def create_rules(apps, schema_editor, *, reverse=False):
    # Existing archives need the same rules as new ones. Seed in a migration
    # so later edits, disabling and deletion survive every init and restart.
    db = schema_editor.connection.alias
    rules = apps.get_model("api", "Rule").objects.using(db)
    tags = apps.get_model("core", "Tag").objects.using(db)

    def create(name, signal, actions, **scope):
        # An owner can already have a rule of the same name. A stable ID
        # distinguishes our fixtures from theirs when reversing the migration.
        pk = uuid5(NAMESPACE_URL, f"https://archivebox.io/admin/rules/{name}")
        defaults = (
            dict(
                ref="archivebox.core.models.Snapshot",
                signal=signal,
                enabled=True,
                actions=actions,
                relationship="",
            )
            | scope
        )
        if reverse:
            # The old webhook schema requires unique (ref, endpoint). Three
            # action-only fixtures cannot all survive with an empty endpoint.
            rules.filter(
                pk=pk,
                name=name,
                num_uses_succeeded=0,
                num_uses_failed=0,
                position=0,
                stop_processing=False,
                stop_on_failure=True,
                endpoint="",
                # TokenField stores an empty token verbatim. Match only
                # untouched HTTP settings without loading credentials.
                auth_token="",
                headers={},
                keep_last_response=False,
                last_response="",
                last_success=None,
                last_failure=None,
                folder_id=None,
                any_folder=False,
                **defaults,
            ).delete()
        elif not rules.filter(pk=pk).exists():
            rules.get_or_create(name=name, defaults={"pk": pk, **defaults})

    create(
        "🛑 Stalled-snapshot-cleanup",
        "PERIODIC",
        [
            {
                "type": "search",
                "query": (
                    "status:started ~modified_at__past_days:2\n"
                    "~archiveresult__modified_at__past_days:2\n"
                    "~archiveresult__start_ts__past_days:2\n"
                    "~archiveresult__end_ts__past_days:2"
                ),
            },
            {"type": "seal_snapshot"},
            {"type": "add_tags", "add_tags": "stalled"},
        ],
    )
    # Keep the delay calculation in the rule's editable Python action.
    retry_code = """\
MAX_RETRIES = 8  # Match retries= in Snapshot search.
BACKOFF_FACTOR = 4


def retry_days(attempt):
    return min(4 * BACKOFF_FACTOR**attempt, 180)


import os
import sys
from datetime import timedelta
from uuid import NAMESPACE_URL, uuid5
from archivebox.config.django import setup_django

setup_django()
from django.db import transaction
from django.utils.timezone import localdate
from archivebox.api.models import Rule
from archivebox.api.snapshot_rules import matching_snapshots, new_crawl
from archivebox.core.models import Snapshot, Tag
from archivebox.crawls.models import Crawl
from archivebox.misc.db import sqlite_immediate_transaction_mode

# Recheck under the lock so other runners see the new crawl.
with sqlite_immediate_transaction_mode("default"), transaction.atomic():
    # The search or the snapshot may change while Python starts.
    source = Snapshot.objects.select_for_update().filter(pk=sys.argv[1]).first()
    rule = Rule.objects.filter(pk=os.environ["ARCHIVEBOX_RULE_ID"], enabled=True).first()
    if not source or not rule or not rule.query or not matching_snapshots(rule, Snapshot.objects.filter(pk=source.pk)).exists():
        sys.exit()
    history = Snapshot.objects.filter(
        url=source.url,
        crawl__created_by_id=source.crawl.created_by_id,
        crawl__persona_id=source.crawl.persona_id,
    ).order_by("-created_at", "-pk")
    if history.values_list("pk", flat=True).first() != source.pk or history.filter(status__in=Snapshot.OPEN_STATES).exists():
        sys.exit()

    # Use the highest count if multiple tags were assigned manually.
    counts = list(source.tags.filter(name__iregex="^retries=[0-9]+$"))
    attempt = max((int(tag.name.split("=")[1]) for tag in counts), default=0)
    if attempt >= MAX_RETRIES:
        sys.exit()

    last = max(source.modified_at, source.downloaded_at or source.modified_at)
    due = last + timedelta(days=retry_days(attempt))
    job = new_crawl(source, {"tags": "retry"}, {"event": sys.argv[3]})
    # Either queue can start work, so publish both dates atomically.
    Crawl.objects.filter(pk=job["crawl_id"]).update(retry_at=due)
    Snapshot.objects.filter(pk=job["snapshot_id"]).update(retry_at=due)
    # Replace the inherited count only on the new seed. Crawl tags
    # would also number unrelated links discovered during this retry.
    seed = Snapshot.objects.get(pk=job["snapshot_id"])
    owner = {"created_by_id": source.crawl.created_by_id}
    count, _ = Tag.get_or_create_by_name(f"retries={attempt + 1}", defaults=owner)
    seed.remove_tag_ids([tag.pk for tag in counts])
    seed.add_tag_ids([count.pk])
    # Each new attempt gets its own classification. Keep explicit crawl tags.
    explicit = {tag.casefold() for tag in seed.crawl.parse_tag_names(seed.crawl.tags_str)}
    if "blocked" not in explicit and Rule.objects.filter(
        pk=uuid5(NAMESPACE_URL, "https://archivebox.io/admin/rules/🏷️ Tag-blocked-snapshots"),
        enabled=True, actions__1__add_tags="blocked",
    ).exists():
        seed.remove_tag_ids(seed.tags.filter(name__iexact="blocked").values_list("pk", flat=True))

    # Mark the source after copying its tags. Creation can precede capture by months.
    tag, _ = Tag.get_or_create_by_name(f"retried={localdate(seed.created_at)}", defaults=owner)
    source.add_tag_ids([tag.pk])
    print(job, due)
"""
    create(
        "↻ Auto-retry-failed-snapshots",
        "PERIODIC",
        [
            {
                "type": "search",
                "query": (
                    "status:sealed retry_at__isnull:true ~modified_at__past_days:4 ~downloaded_at__past_days:4\n"
                    "~tags__name__istartswith:retried= ~tags__name__exact:retries=8 AND (\n"
                    "  (tags__name__exact:stalled AND ~tags__name__exact:retry) OR\n"
                    # A saved screenshot or DOM can just be the rate-limit page.
                    # Chrome emits retry_at for a usable Retry-After response.
                    "  (tags__name__exact:blocked AND (\n"
                    '    archiveresult__chrome__on_snapshot__30_chrome_navigate__failed__output_str__iregex:"^HTTP 429(:| |$)" OR\n'
                    '    archiveresult__chrome__on_snapshot__30_chrome_navigate__failed__output_json__status__regex:"^429$" OR\n'
                    '    (archiveresult__chrome__on_snapshot__30_chrome_navigate__failed__output_json__status__regex:"^503$" AND\n'
                    '     archiveresult__chrome__on_snapshot__30_chrome_navigate__failed__output_json__retry_at__regex:"^[0-9]{4}-")\n'
                    "  )) OR\n"
                    "  (failed_plugins__gte:4 AND failed_plugins__gte:saved_plugins) OR\n"
                    # Older captures can have successful outputs without recorded byte sizes.
                    "  ((failed_plugins__gt:0 OR tags__name__exact:stalled) AND ~archiveresult__status__exact:succeeded)\n)"
                ),
            },
            {"type": "python", "code": retry_code},
        ],
    )
    tag = tags.filter(name__iexact="depth=1").first()
    if tag is None:
        if reverse:
            return
        tag = tags.create(name="depth=1")
    create(
        "🏷️ Set-depth-via-tags",
        "TAGGED",
        [{"type": "new_crawl", "max_depth": 1, "only_new": True}],
        relationship=str(tag.pk),
    )


def remove_defaults(apps, schema_editor):
    create_rules(apps, schema_editor, reverse=True)


class Migration(migrations.Migration):
    dependencies = [("api", "0007_rename_outboundwebhook_rule"), ("core", "0069_default_smart_folders")]
    operations = [migrations.RunPython(create_rules, remove_defaults)]
