from datetime import timedelta

import pytest
from django.db.models.deletion import ProtectedError
from django.utils import timezone

from archivebox.machine.models import ConfigSet, Process

pytestmark = pytest.mark.django_db


def test_configset_records_runtime_and_resolves_only_the_pinned_versions(crawl):
    process = Process.current()
    root = ConfigSet.from_config({"TITLE_TIMEOUT": 10, "DELETE_AFTER": 0, "USE_COLOR": True}, created_from_label="env vars")
    source = ConfigSet.objects.create(parent=root, created_from=crawl, created_from_label="Crawl", config={"TITLE_TIMEOUT": 20})
    values = {"TITLE_TIMEOUT": 20, "USE_COLOR": 1, "EXTRA_CONTEXT": None, "PLUGINS": ""}
    child = ConfigSet.from_config(values, parent=source, created_from_label="hook overrides")
    sibling = ConfigSet.objects.create(parent=source, created_from_label="snapshot", config={"TITLE_TIMEOUT": 30})
    crawl.config = {"TITLE_TIMEOUT": 50}
    crawl.save(update_fields=["config"])

    child = ConfigSet.objects.get(pk=child.pk)
    assert child.pk.version == 7
    assert child.created_at.utcoffset() == timedelta(0)
    assert not hasattr(child, "modified_at")
    assert child.process == process
    assert child.machine == process.machine
    assert child.created_from is None
    assert child.parent.created_from == crawl
    assert child.parent.parent == root
    assert child.config == {"USE_COLOR": 1, "EXTRA_CONTEXT": None, "PLUGINS": ""}
    assert child.removed_keys == ["DELETE_AFTER"]
    assert child.get_config() == values
    assert type(child.get_config()["USE_COLOR"]) is int
    assert sibling.get_config() == {"TITLE_TIMEOUT": 30, "DELETE_AFTER": 0, "USE_COLOR": True}
    assert root.get_config() == {"TITLE_TIMEOUT": 10, "DELETE_AFTER": 0, "USE_COLOR": True}


def test_configset_source_deletion_preserves_history(crawl, django_user_model):
    user = django_user_model.objects.create_user(username="config-author")
    first = ConfigSet.objects.create(created_from=user, created_from_label="User", config={"TIMEOUT": 20})
    last = ConfigSet.objects.create(parent=first, created_from=crawl, created_from_label="Crawl", config={"PLUGINS": "title"})
    assert ConfigSet.objects.get(pk=first.pk).created_from == user
    user.delete()
    first.refresh_from_db()
    assert first.created_from_id is None and first.created_from_type_id is None
    assert ConfigSet.objects.get(pk=last.pk).created_from == crawl
    type(crawl).objects.filter(pk=crawl.pk).delete()
    last.refresh_from_db()
    assert last.created_from_id is None and last.created_from_type_id is None
    assert last.created_from is None
    assert last.created_from_label == "Crawl"
    assert last.get_config() == {"TIMEOUT": 20, "PLUGINS": "title"}


def test_configset_is_append_only():
    row = ConfigSet.objects.create(created_from_label="Machine", config={"TIMEOUT": 10})
    row.config["TIMEOUT"] = 30
    with pytest.raises(ValueError, match="append-only"):
        row.save()
    with pytest.raises(ValueError, match="append-only"):
        ConfigSet.objects.filter(pk=row.pk).update(config={})
    with pytest.raises(ValueError, match="append-only"):
        ConfigSet.objects.bulk_update([row], ["config"])
    with pytest.raises(ValueError, match="append-only"):
        ConfigSet.objects.bulk_create([row], update_conflicts=True, update_fields=["config"], unique_fields=["id"])
    with pytest.raises(ValueError, match="append-only"):
        row.delete()
    with pytest.raises(ValueError, match="append-only"):
        ConfigSet.objects.all().delete()
    with pytest.raises(ProtectedError):
        row.process.delete()
    row.refresh_from_db()
    assert row.config == {"TIMEOUT": 10}


def test_configset_does_not_store_sensitive_config():
    row = ConfigSet.from_config({"SECRET_KEY": "private", "TITLE_TIMEOUT": 30}, created_from_label="env vars")
    row.refresh_from_db()
    assert row.config == {"TITLE_TIMEOUT": 30}
    assert row.get_config() == {"TITLE_TIMEOUT": 30}


def test_expired_process_referenced_by_configset_does_not_block_retention():
    row = ConfigSet.objects.create(created_from_label="env vars")
    due = timezone.now() - timedelta(minutes=2)
    Process.objects.filter(pk=row.process_id).update(status="exited", delete_at=due)
    other = Process.objects.create(machine=row.machine, status="exited", delete_at=due + timedelta(seconds=5))
    assert Process.delete_expired(batch_size=1, backfill_missing=False) == 1
    assert not Process.objects.filter(pk=other.pk).exists()
    assert Process.objects.filter(pk=row.process_id).exists()


def test_configset_cannot_be_reparented_or_resolve_unsaved_values():
    root = ConfigSet.objects.create(created_from_label="env vars", config={"TITLE_TIMEOUT": 30})
    other = ConfigSet.objects.create(created_from_label="Machine")
    root.config["TITLE_TIMEOUT"] = 100
    child = ConfigSet.from_config({"TITLE_TIMEOUT": 100}, created_from_label="Crawl", parent=root)
    assert child.config == {"TITLE_TIMEOUT": 100}
    with pytest.raises(ValueError, match="append-only"):
        other.children.add(child)
    child.refresh_from_db()
    assert child.parent == root
    assert child.get_config() == {"TITLE_TIMEOUT": 100}


def test_configset_source_process_is_distinct_from_writer():
    writer = Process.current()
    hook = Process.objects.create(machine=writer.machine, process_type="hook", status="exited")
    row = ConfigSet.objects.create(created_from_label="hook overrides", created_from=hook)
    row.refresh_from_db()
    assert row.process == writer
    assert row.created_from == hook
    hook.delete()
    row.refresh_from_db()
    assert row.process == writer
    assert row.created_from is None


def test_configset_rejects_ambiguous_history():
    with pytest.raises(ValueError, match="source label"):
        ConfigSet.objects.create(created_from_label=" ")
    with pytest.raises(ValueError, match="saved parent"):
        ConfigSet.objects.create(created_from_label="Crawl", parent=ConfigSet(created_from_label="Machine"))
    with pytest.raises(ValueError, match="Removed config keys"):
        ConfigSet.objects.create(created_from_label="Crawl", config={"TIMEOUT": None}, removed_keys=["TIMEOUT"])
    assert not ConfigSet.objects.exists()
