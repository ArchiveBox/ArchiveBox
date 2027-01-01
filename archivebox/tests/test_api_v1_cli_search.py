import pytest

from archivebox.core.models import Snapshot
from archivebox.crawls.models import Crawl
from .conftest import api_client_request, init_archive


pytestmark = pytest.mark.django_db(transaction=True)


def test_basic_success_case_request(client, tmp_path, api_admin_user, api_headers):
    crawl = Crawl.objects.create(urls="https://example.com/api-cli-search-basic", created_by=api_admin_user)
    Snapshot.objects.create(url="https://example.com/api-cli-search-basic", crawl=crawl)

    response = api_client_request(
        client,
        "post",
        "/api/v1/cli/search",
        payload={
            "filter_patterns": ["https://example.com/api-cli-search-basic"],
            "filter_type": "exact",
            "as_json": True,
            "as_html": False,
            "as_csv": "",
            "with_headers": False,
        },
        headers=api_headers,
    )

    assert response.status_code == 200, response.content
    assert response.json()["success"] is True


def test_cli_query_defaults(client, tmp_path, api_admin_user, api_headers):
    init_archive(tmp_path)
    urls = ["https://docs.python.org/3/library/json.html", "https://docs.python.org/3/library/csv.html", "https://www.sqlite.org/lang.html"]
    crawl = Crawl.objects.create(urls="\n".join(urls), created_by=api_admin_user)
    for url in urls:
        Snapshot.objects.create(url=url, crawl=crawl)
    filters = {"filter_patterns": ["(site:python.org OR site:sqlite.org) AND ~url:csv"], "sort": "url"}

    def post(command, **options):
        response = api_client_request(client, "post", f"/api/v1/cli/{command}", payload={**filters, **options}, headers=api_headers)
        assert response.status_code == 200, response.content
        return response.json()["result"]

    for command in ("search", "update", "remove"):
        for pattern in ("  ", "(site:python.org"):
            response = api_client_request(
                client,
                "post",
                f"/api/v1/cli/{command}",
                payload={"filter_patterns": [pattern]},
                headers=api_headers,
            )
            assert response.status_code == 400, response.content
    assert Snapshot.objects.count() == len(urls)

    assert [row["url"] for row in post("search")] == [urls[0], urls[2]]
    assert post("update", migrate_only=True)["matched_count"] == 2
    assert post("remove", url__icontains="python.org")["removed_count"] == 1
    assert set(Snapshot.objects.values_list("url", flat=True)) == set(urls[1:])
