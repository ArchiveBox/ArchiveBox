import pytest

from archivebox.core.models import Snapshot, SnapshotTag, Tag
from archivebox.tests.conftest import API_TEST_HOST, api_client_request


pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def merge_records(crawl):
    first = Tag.objects.create(name="API merge first")
    second = Tag.objects.create(name="API merge second")
    target = Tag.objects.create(name="API merge target")
    other = Tag.objects.create(name="API merge unrelated")
    snapshots = [Snapshot.objects.create(url=f"https://example.com/api-merge/{i}", crawl=crawl) for i in range(3)]
    snapshots[0].tags.set([first, second, target, other])
    snapshots[1].tags.set([first])
    snapshots[2].tags.set([second])
    return first, second, target, other, snapshots


def post_merge(client, api_headers, payload):
    return api_client_request(
        client,
        "post",
        "/api/v1/core/tags/merge/",
        payload=payload,
        headers=api_headers,
    )


def test_merge_tag_ids_reuses_selected_target(client, api_headers, merge_records):
    first, second, target, other, snapshots = merge_records

    response = post_merge(client, api_headers, {"tag_ids": [first.pk, second.pk, target.pk], "name": target.name.lower()})

    assert response.status_code == 200, response.content
    assert response.json() == {
        "success": True,
        "tag_id": target.pk,
        "tag_name": target.name,
        "retired_count": 2,
        "snapshot_count": 3,
    }
    assert not Tag.objects.filter(pk__in=[first.pk, second.pk]).exists()
    assert Tag.objects.filter(pk=other.pk).exists()
    assert SnapshotTag.objects.filter(tag=target).count() == 3
    assert snapshots[0].tags.filter(pk=other.pk).exists()


def test_merge_tag_names_creates_new_target(client, api_headers, merge_records):
    first, second, target, other, snapshots = merge_records

    response = post_merge(client, api_headers, {"tag_names": [first.name, second.name], "name": "API merge canonical"})

    assert response.status_code == 200, response.content
    body = response.json()
    assert body["success"] is True
    assert body["tag_name"] == "API merge canonical"
    assert body["retired_count"] == 2
    assert body["snapshot_count"] == 3
    created = Tag.objects.get(pk=body["tag_id"])
    assert created.name == "API merge canonical"
    assert not Tag.objects.filter(pk__in=[first.pk, second.pk]).exists()
    assert SnapshotTag.objects.filter(tag=created).count() == 3
    assert Tag.objects.filter(pk=target.pk).exists()


def test_merge_single_tag_into_existing_target(client, api_headers, merge_records):
    first, second, target, _other, snapshots = merge_records

    response = post_merge(client, api_headers, {"tag_names": [first.name], "name": target.name})

    assert response.status_code == 200, response.content
    body = response.json()
    assert body["tag_id"] == target.pk
    assert body["retired_count"] == 1
    assert body["snapshot_count"] == 2
    assert not Tag.objects.filter(pk=first.pk).exists()
    assert Tag.objects.filter(pk=second.pk).exists()
    assert set(snapshots[0].tags.values_list("name", flat=True)) == {target.name, second.name, "API merge unrelated"}
    assert set(snapshots[1].tags.values_list("name", flat=True)) == {target.name}


def test_merge_rejects_invalid_requests(client, api_headers, merge_records):
    first, _second, target, _other, _snapshots = merge_records

    empty = post_merge(client, api_headers, {"name": target.name})
    assert empty.status_code == 400
    assert "Provide at least one tag id or name" in empty.json()["detail"]

    missing_id = post_merge(client, api_headers, {"tag_ids": [999999999], "name": target.name})
    assert missing_id.status_code == 404
    assert "Tag not found" in missing_id.json()["detail"]

    missing_name = post_merge(client, api_headers, {"tag_names": ["does not exist"], "name": target.name})
    assert missing_name.status_code == 404
    assert "Tag not found" in missing_name.json()["detail"]

    too_many = post_merge(
        client,
        api_headers,
        {"tag_names": [f"over-limit-{index}" for index in range(51)], "name": target.name},
    )
    assert too_many.status_code == 400
    assert "Select between 1 and 50 tags" in too_many.json()["detail"]

    same_target = post_merge(client, api_headers, {"tag_ids": [first.pk], "name": first.name})
    assert same_target.status_code == 400
    assert "Choose a different existing tag" in same_target.json()["detail"]
    assert Tag.objects.filter(pk=first.pk).exists()


def test_merge_requires_api_authentication(client, merge_records):
    first, second, target, _other, _snapshots = merge_records

    response = api_client_request(
        client,
        "post",
        "/api/v1/core/tags/merge/",
        payload={"tag_ids": [first.pk, second.pk], "name": target.name},
        headers={"HTTP_HOST": API_TEST_HOST},
    )

    assert response.status_code in (401, 403), response.content
    assert Tag.objects.filter(pk__in=[first.pk, second.pk]).count() == 2
