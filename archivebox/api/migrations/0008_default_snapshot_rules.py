"""Install editable rules once in new and existing collections."""

from uuid import NAMESPACE_URL, uuid5

from django.db import migrations


def create_rules(apps, schema_editor, *, reverse=False):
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
        "UPDATE",
        [
            {
                "type": "search",
                "periodic": True,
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
MAX_RETRIES = 8


def retry_days(attempt):
    return min(4 * 4**attempt, 180)


import sys
from datetime import timedelta
from archivebox.config.django import setup_django

setup_django()
from django.db import transaction
from django.utils.timezone import localdate
from archivebox.api.snapshot_rules import new_crawl
from archivebox.core.models import Snapshot, Tag
from archivebox.crawls.models import Crawl
from archivebox.misc.db import sqlite_immediate_transaction_mode

# Recheck under the lock so other runners see the new crawl.
with sqlite_immediate_transaction_mode("default"), transaction.atomic():
    source = Snapshot.objects.select_for_update().get(pk=sys.argv[1])
    history = Snapshot.objects.filter(
        url=source.url,
        crawl__created_by_id=source.crawl.created_by_id,
        crawl__persona_id=source.crawl.persona_id,
    ).order_by("-created_at", "-pk")
    recent = list(history.values_list("pk", flat=True)[:MAX_RETRIES])
    if recent[0] != source.pk or history.filter(status__in=Snapshot.OPEN_STATES).exists():
        sys.exit()

    # Count consecutive retries. An untagged capture starts over.
    retries = set(history.filter(pk__in=recent, tags__name__iexact="retry").values_list("pk", flat=True))
    attempt = next((i for i, pk in enumerate(recent) if pk not in retries), len(recent))
    if attempt >= MAX_RETRIES:
        sys.exit()

    last = max(source.modified_at, source.downloaded_at or source.modified_at)
    due = last + timedelta(days=retry_days(attempt))
    job = new_crawl(source, {"tags": "retry"}, {"event": sys.argv[3]})
    # Either queue can start work, so publish both dates atomically.
    Crawl.objects.filter(pk=job["crawl_id"]).update(retry_at=due)
    Snapshot.objects.filter(pk=job["snapshot_id"]).update(retry_at=due)
    # Mark the source after its tags have been copied. The new snapshot
    # can be created months before its scheduled capture.
    created = Snapshot.objects.values_list("created_at", flat=True).get(pk=job["snapshot_id"])
    tag, _ = Tag.get_or_create_by_name(f"retried={localdate(created)}", defaults={"created_by_id": source.crawl.created_by_id})
    source.add_tag_ids([tag.pk])
    print(job, due)
"""
    create(
        "↻ Auto-retry-failed-snapshots",
        "CAPTURE_COMPLETED",
        [
            {
                "type": "search",
                "periodic": True,
                "query": (
                    "status:sealed ~modified_at__past_days:4 ~downloaded_at__past_days:4 AND (\n"
                    "  (tags__name__exact:stalled AND ~tags__name__exact:retry) OR\n"
                    "  (failed_plugins__gte:4 AND failed_plugins__gte:saved_plugins) OR\n"
                    "  (failed_plugins__gt:0 AND saved_plugins__exact:0)\n)"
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
