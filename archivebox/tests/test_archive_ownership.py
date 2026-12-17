from pathlib import Path

import pytest

from archivebox.core.permissions import permits_snapshot_link
from archivebox.misc.archive_ownership import same_archive_owner


@pytest.mark.parametrize(
    ("source", "targets"),
    [
        ("public", ("public",)),
        ("unlisted", ("public", "unlisted")),
        ("private", ("public", "unlisted", "private")),
        ("unknown", ()),
    ],
)
def test_snapshot_link_visibility(source, targets):
    permissions = ("public", "unlisted", "private", "unknown")
    assert tuple(target for target in permissions if permits_snapshot_link(source, target)) == targets


def test_archive_owners_are_compared_by_directory_component():
    users = Path("/collection/archive/users")
    source = users / "alice" / "snapshots" / "article"
    assert same_archive_owner(users, source, users / "alice" / "snapshots" / "video")
    assert not same_archive_owner(users, source, users / "alice2" / "snapshots" / "video")
    assert not same_archive_owner(users, source, users.parent / "1734379200")


@pytest.mark.django_db
def test_snapshot_form_keeps_ownership_when_reassigning_crawl(snapshot, django_user_model):
    from django.forms import modelform_factory

    from archivebox.core.admin_snapshots import SnapshotAdminForm
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl

    owner = snapshot.crawl.created_by
    recipient = django_user_model.objects.create_user(username="transfer-form-recipient")
    same_owner = Crawl.objects.create(created_by=owner, urls="https://www.iana.org/domains/reserved")
    different_owner = Crawl.objects.create(created_by=recipient, urls="https://www.iana.org/domains/reserved")
    form_class = modelform_factory(Snapshot, form=SnapshotAdminForm, fields=("url", "crawl", "permissions_config"))

    def form(crawl):
        instance = Snapshot.objects.get(pk=snapshot.pk)
        return form_class(data={"url": instance.url, "crawl": crawl.pk, "permissions_config": "private"}, instance=instance)

    accepted = form(same_owner)
    assert accepted.is_valid(), accepted.errors
    rejected = form(different_owner)
    assert not rejected.is_valid()
    assert "transfer ownership from the Crawl page" in rejected.errors["crawl"][0]
