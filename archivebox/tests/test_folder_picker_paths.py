"""Native destination pickers retain distinct ancestor paths and validation."""

import pytest
from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory

pytestmark = pytest.mark.django_db


def test_native_folder_picker_paths_and_destination_filters(admin_user, admin_client):
    from django.core.exceptions import ValidationError
    from archivebox.api.models import Rule
    from archivebox.core.models import Folder
    from archivebox.core.forms import AddLinkForm
    from archivebox.crawls.admin import CrawlAdminForm
    from archivebox.importers.catalog import get_importer
    from archivebox.importers.forms import ImporterSourceForm
    from archivebox.api.webhook_views import editor_data

    first = Folder.objects.create(name="Research", position=0)
    second = Folder.objects.create(name="Work", position=1)
    child = Folder.objects.create(name="Papers", parent=first)
    other = Folder.objects.create(name="Papers", parent=second)
    smart = Folder.objects.create(name="Smart", rules={"field": "url", "lookup": "icontains", "value": "news"})
    expected = {child.pk: "Research / Papers", other.pk: "Work / Papers"}
    request = RequestFactory().get("/add/")
    request.user = admin_user
    add = AddLinkForm(request=request)
    crawl = CrawlAdminForm()
    importer = ImporterSourceForm(definition=get_importer("importer_rss", "feed"))
    for form in (add, crawl, importer):
        empty = str(form["folder"])
        assert all(str(pk) not in empty for pk in expected)
        for pk, label in expected.items():
            selected = form.fields["folder"].widget.render("folder", pk)
            assert f'value="{pk}" selected>{label}</option>' in selected
            assert all(str(other_pk) not in selected for other_pk in expected if other_pk != pk)
        assert form.fields["folder"].clean(str(child.pk)).pk == child.pk
        with pytest.raises(ValidationError, match="valid choice"):
            form.fields["folder"].clean(str(smart.pk))
    assert list(getattr(add.fields["folder"], "choices"))[0] == ("", "No folder")
    assert list(getattr(crawl.fields["folder"], "choices"))[0] == ("", "No folder")
    choices = admin_client.get("/api/v1/core/folders/autocomplete/", {"q": "Papers", "destination": "true"})
    assert choices.status_code == 200
    assert {row["id"]: row["name"] for row in choices.json()["choices"]} == {str(pk): label for pk, label in expected.items()}
    importer.cleaned_data = {"folder": smart}
    with pytest.raises(ValidationError, match="regular folder"):
        importer.clean_folder()
    assert editor_data()["folders"] == []
    Rule.objects.create(
        name="Selected folder paths",
        ref="archivebox.core.models.Snapshot",
        signal="UPDATE",
        folder=child,
        actions=[{"type": "folder", "folder_id": str(other.pk)}],
        enabled=False,
        created_by=admin_user,
    )
    schema = {row["id"]: row["name"] for row in editor_data()["folders"]}
    assert all(schema[str(pk)] == label for pk, label in expected.items())
    request.user = AnonymousUser()
    assert "folder" not in AddLinkForm(request=request).fields
