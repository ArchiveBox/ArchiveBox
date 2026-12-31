"""Run the query interpreter through registered plugin executables and real snapshot storage."""

from archivebox.tests import require
import json
import os
import subprocess
from uuid import UUID

import pytest
from abx_plugins import get_plugins_dir

from archivebox.config.common import get_config
from archivebox.config.constants import CONSTANTS
from archivebox.core.models import ArchiveResult, Snapshot
from archivebox.search.interpreter import SnapshotSearch

pytestmark = pytest.mark.django_db


def output(snapshot, path, text):
    dest = snapshot.output_dir / path
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(text, encoding="utf-8")


def run_hook(snapshot, plugin, *args, **config):
    (hook,) = (get_plugins_dir() / plugin).glob("on_Snapshot__*.py")
    dest = snapshot.output_dir / plugin
    dest.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        [str(hook), "--url", snapshot.url, *args],
        cwd=dest,
        env={**os.environ, "DATA_DIR": str(CONSTANTS.DATA_DIR), "SNAP_DIR": str(snapshot.output_dir), **config},
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    )
    records = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    assert any(record.get("status") == "succeeded" for record in records), result.stdout


def test_link_operators_follow_real_outlinks_in_both_directions_within_scope(crawl):
    source = Snapshot.objects.create(crawl=crawl, url="https://archive.example/reader")
    destination = Snapshot.objects.create(crawl=crawl, url="https://papers.example/ABC")
    private = Snapshot.objects.create(crawl=crawl, url="https://private.example/paper")
    output(source, "dom/output.html", f'<a href="{destination.url}">Read</a><a href="{private.url}">Draft</a>')
    run_hook(source, "parse_html_urls")

    scope = Snapshot.objects.filter(pk__in=[source.pk, destination.pk])
    assert list(SnapshotSearch(scope, 'linksto:"papers.example/ABC"').stream()) == [source.pk]
    assert list(SnapshotSearch(scope, 'linksto:"papers.example/abC"').stream()) == []
    assert list(SnapshotSearch(scope, "linkedfrom:archive.example").stream()) == [destination.pk]
    assert list(SnapshotSearch(scope.exclude(pk=source.pk), "linkedfrom:archive.example").stream()) == []


def test_search_and_recursive_crawl_share_saved_plugin_urls(crawl):
    from archivebox.plugins.hooks import collect_urls_from_plugins

    source = Snapshot.objects.create(crawl=crawl, url="https://news.example/story")
    target = Snapshot.objects.create(crawl=crawl, url="https://article.example/paper")
    # An old/custom parser need no longer be installed. Recursive discovery
    # also accepts plain URL lines and strips dangling prose punctuation.
    output(source, "retired_parser/urls.jsonl", target.url + ",\n")
    records = collect_urls_from_plugins(source.output_dir)
    assert [(row["plugin"], row["url"]) for row in records] == [("retired_parser", target.url)]
    scope = Snapshot.objects.filter(pk__in=[source.pk, target.pk])
    for streaming in (False, True):
        assert list(SnapshotSearch(scope, "linkedfrom:news.example", streaming=streaming).stream()) == [target.pk]
        assert list(SnapshotSearch(scope, "linksto:article.example", streaming=streaming).stream()) == [source.pk]


def test_links_in_pre_migration_output_directory(crawl):
    source = Snapshot.objects.create(crawl=crawl, url="https://legacy.example/", fs_version="0.9.0")
    target = Snapshot.objects.create(crawl=crawl, url="https://already-archived.example/")
    standard = source.get_storage_path_for_version(source.fs_version)
    legacy = standard.with_name(str(UUID(str(source.pk))))
    folder = legacy / "custom_parser"
    folder.mkdir(parents=True)
    (folder / "urls.jsonl").write_text(target.url)
    assert source.output_dir == legacy
    assert list(SnapshotSearch(Snapshot.objects.all(), "linkedfrom:legacy.example").stream()) == [target.pk]


def test_quoted_and_unquoted_link_values_match_the_same_substring(crawl):
    page = "https://news.ycombinator.com/some/specific/page"
    first, other = (Snapshot.objects.create(crawl=crawl, url=url) for url in (page, page + "/other"))
    # Cover both saved output and the database edge kept by recursive capture.
    target = Snapshot.objects.create(crawl=crawl, url="https://articles.example/a")
    child = Snapshot.objects.create(crawl=crawl, url=target.url + "/part", parent_snapshot=other)
    output(first, "parser/urls.jsonl", target.url)
    output(other, "parser/urls.jsonl", child.url)
    scope = Snapshot.objects.all()
    assert set(SnapshotSearch(scope, f'linkedfrom:^"{page}"$').stream()) == {target.pk}
    assert set(SnapshotSearch(scope, f'linksto:^"{target.url}"$').stream()) == {first.pk}
    assert set(SnapshotSearch(scope, "linkedfrom:ycombinator.com").stream()) == {target.pk, child.pk}
    for field, value, expected in (
        ("linkedfrom", page, {target.pk, child.pk}),
        ("linksto", target.url, {first.pk, other.pk}),
        ("linkedto", target.url, {first.pk, other.pk}),
    ):
        for operand in (value, json.dumps(value)):
            assert set(SnapshotSearch(scope, f"{field}:{operand}").stream()) == expected


def test_indexed_url_proofs_preserve_off_host_and_file_only_matches(crawl):
    source = Snapshot.objects.create(crawl=crawl, url="https://sub.library.example/a")
    other = Snapshot.objects.create(crawl=crawl, url="https://elsewhere.example/path/LIBRARY.EXAMPLE")
    linked = Snapshot.objects.create(crawl=crawl, url="https://article.example/1", parent_snapshot=source)
    indirect = Snapshot.objects.create(crawl=crawl, url="https://article.example/2")
    output(other, "parser/urls.jsonl", indirect.url)
    scope = Snapshot.objects.all().order_by()
    search = SnapshotSearch(scope, "linkedfrom:library.example", streaming=True)
    assert list(search.witnesses(search.indexed_evidence[search.tree])) == [linked.pk]
    assert list(search.stream()) == [linked.pk, indirect.pk]
    for operator in ("linkedto", "linksto"):
        search = SnapshotSearch(scope, f"{operator}:article.example", streaming=True)
        assert list(search.witnesses(search.indexed_evidence[search.tree])) == [source.pk]
        assert list(search.stream()) == [source.pk, other.pk]
    assert list(SnapshotSearch(scope, "linkedfrom:LIBRARY.EXAMPLE", streaming=True).stream()) == [indirect.pk]


@pytest.mark.parametrize("value", ["library.example", "https://library.example/ABC", "library.example/ABC"])
def test_url_operator_prefers_indexed_matches_and_keeps_embedded_urls(crawl, value):
    scope = Snapshot.objects.all().order_by()
    embedded = Snapshot.objects.create(crawl=crawl, url=f"https://elsewhere.example/?return={value}")
    prefix = Snapshot.objects.create(crawl=crawl, url="https://library.example/ABC/paper")
    Snapshot.objects.create(crawl=crawl, url="https://unrelated.example", title=value)
    search = SnapshotSearch(scope, f'url:"{value}"', streaming=True)
    assert list(search.stream()) == [prefix.pk, embedded.pk]
    assert set(search.queryset().values_list("pk", flat=True)) == {prefix.pk, embedded.pk}
    assert list(SnapshotSearch(scope.exclude(pk=prefix.pk), f'url:"{value}"', streaming=True).stream()) == [embedded.pk]
    Snapshot.objects.filter(pk__in=[prefix.pk, embedded.pk]).update(title="Matching article")
    combined = SnapshotSearch(scope, f'url:"{value}" AND title:article', streaming=True)
    assert list(combined.stream()) == [prefix.pk, embedded.pk]
    assert list(SnapshotSearch(scope.order_by("url"), f'url:"{value}"', streaming=True).stream()) == [embedded.pk, prefix.pk]


def test_native_substrings_preserve_literal_unicode_and_punctuation(crawl):
    import re
    from django_abx_search.language import has_uppercase, substring

    names = ["a%_b", "aXXb", "Key", "Key", "key", "ſtudy", "İstanbul", "café", "CAFÉ"]
    for i, name in enumerate(names):
        Snapshot.objects.create(crawl=crawl, url=f"https://strings.example/{i}", title=name)
    for text in ("%_", "key", "Key", "study", "istanbul", "café", "CAFÉ"):
        # The original regex lookup is the reference for this database's
        # Unicode folding (PostgreSQL uses its configured collation).
        reference = Snapshot.objects.filter(**{"title__regex" if has_uppercase(text) else "title__iregex": re.escape(text)})
        assert set(Snapshot.objects.filter(substring("title", text)).values_list("title", flat=True)) == set(
            reference.values_list("title", flat=True),
        )


def test_meta_search_matches_json_values_and_shared_crawls(crawl):
    from django.db import connections

    crawl.config = {"title_only_key": False, "nested": [{"label": "ſtudy notes", "number": 58197302}]}
    crawl.save(update_fields=["config"])
    first, second = (
        Snapshot.objects.create(crawl=crawl, url=f"https://queries.example/{index}", config={"flag": index == 1}) for index in range(2)
    )
    scope = Snapshot.objects.filter(pk__in=[first.pk, second.pk])

    def matches(query, *, public=False):
        search = SnapshotSearch(scope, "meta:" + query, public=public)
        return set(search.queryset().values_list("pk", flat=True))

    assert matches("notes") == {first.pk, second.pk}
    assert not matches("title_only_key")
    assert matches("true") == {second.pk}
    assert matches("58197302") == {first.pk, second.pk}
    assert not matches("notes", public=True)
    if connections[scope.db].vendor == "sqlite":
        # Django serializes the long s as a Unicode escape in SQLite JSON.
        # Its decoded scalar uses the same Unicode-insensitive lookup as text.
        assert matches("study") == {first.pk, second.pk}
        assert not matches("Study")


def test_metadata_skips_impossible_scalar_casts_without_losing_numeric_matches(crawl):
    from django.db import connection

    snap = Snapshot.objects.create(
        id=UUID("abcdef00-1234-1234-1234-123456789abc"),
        crawl=crawl,
        url="https://github.com/sqlite/sqlite",
        output_size=58794361,
    )
    scope = Snapshot.objects.filter(crawl=crawl)
    for term in ("github", "abcdef00", "58794361", snap.created_at.strftime("%Y-%m-%d")):
        assert list(SnapshotSearch(scope, "meta:" + term).queryset()) == [snap]
    if connection.vendor == "sqlite":
        sql = str(SnapshotSearch(scope, "meta:github").queryset().values("pk").order_by().query)
        assert 'CAST("core_snapshot"."output_size" AS text)' not in sql
        assert 'CAST("core_snapshot"."created_at" AS text)' not in sql
        assert 'CAST("core_snapshot"."id" AS text)' not in sql


def test_absent_json_substrings_do_not_visit_unrelated_entries(crawl):
    from django.db import connection
    from archivebox.search.language import ConfigContains, recorded_path_contains

    snap = Snapshot.objects.create(crawl=crawl, url="https://sqlite.org/json1.html")
    result = ArchiveResult.objects.create(snapshot=snap, plugin="wget")
    steps = []
    for width in (32, 1024):
        # Non-ASCII metadata is common in manifests. Its escaped representation
        # must not force a traversal when it cannot produce the searched text.
        entries = {f"assets/figure-{i}.svg": {"caption": "café"} for i in range(width)}
        Snapshot.objects.filter(pk=snap.pk).update(config=entries)
        ArchiveResult.objects.filter(pk=result.pk).update(output_files=entries)
        counts = []
        for predicate in (ConfigContains("config", "quaternions"), recorded_path_contains("quaternions")):
            count = 0

            def progress():
                nonlocal count
                count += 1
                return 0

            if connection.vendor == "sqlite":
                connection.connection.set_progress_handler(progress, 1)
            try:
                assert not list(Snapshot.objects.filter(pk=snap.pk).filter(predicate).values_list("pk", flat=True))
            finally:
                if connection.vendor == "sqlite":
                    connection.connection.set_progress_handler(None, 0)
            counts.append(count)
        steps.append(counts)
    # A 32-fold larger irrelevant object should not enumerate 32 times as many
    # entries. Relative VM work avoids machine-speed and SQLite-version limits.
    if connection.vendor == "sqlite":
        assert all(large < small * 2 for small, large in zip(*steps, strict=True)), steps


def test_json_substring_prefilters_preserve_escapes_and_value_boundaries(crawl):
    from django.db import connection
    from archivebox.search.language import ConfigContains, recorded_path_contains

    examples = [
        '{"quaternions.html": "quaternions"}',
        r'{"qu\u0061ternions.html": "qu\u0061ternions"}',
        r'{"qu\u0041ternions.html": "qu\u0041ternions"}',
        '{"quaternionſ.html": "quaternionſ"}',
        '{"quaternİons.html": "quaternİons"}',
        '{"quaternıons.html": "quaternıons"}',
        '{"Keyboard.html": "Keyboard"}',
        '{"ſtudy.html": "ſtudy"}',
        '{"other.html": "quaternions"}',
        '{"quaternions.html": "other"}',
        json.dumps({"quaternions"[:5]: "quaternions"[5:]}),
    ]
    rows = []
    for index, raw in enumerate(examples):
        snap = Snapshot.objects.create(crawl=crawl, url=f"https://sqlite.org/json1.html?case={index}")
        result = ArchiveResult.objects.create(snapshot=snap, plugin="wget")
        # Preserve both literal Unicode and valid ASCII escapes in the stored
        # JSON. Re-serializing through JSONField would erase that distinction.
        with connection.cursor() as cursor:
            cursor.execute("UPDATE core_snapshot SET config = %s WHERE id = %s", [raw, snap.pk.hex])
            cursor.execute("UPDATE core_archiveresult SET output_files = %s WHERE id = %s", [raw, result.pk.hex])
        rows.append(snap)
    scope = Snapshot.objects.filter(pk__in=[row.pk for row in rows])
    import re
    from django.db.models import Value
    from django.db.models.lookups import IRegex, Regex
    from django_abx_search.language import has_uppercase

    for needle in ("quaternions", "quAternions", "quaternions.html", "html", "keyboard", "study"):
        lookup = Regex if has_uppercase(needle) else IRegex
        expected = [set(), set()]
        for row, raw in zip(rows, examples, strict=True):
            decoded = json.loads(raw)
            # Compare decoded text with the backend's original regex semantics;
            # PostgreSQL's locale and Python need not fold Unicode identically.
            for matches, texts in zip(expected, (decoded.values(), decoded.keys()), strict=True):
                if any(scope.filter(lookup(Value(text), Value(re.escape(needle)))).exists() for text in texts):
                    matches.add(row.pk)
        assert set(scope.filter(ConfigContains("config", needle)).values_list("pk", flat=True)) == expected[0]
        assert set(scope.filter(recorded_path_contains(needle)).values_list("pk", flat=True)) == expected[1]


def test_metadata_waves_preserve_boolean_membership_and_explicit_sort(crawl):
    from archivebox.search.interpreter import sql_snapshot_search

    host = Snapshot.objects.create(crawl=crawl, url="https://en.wikipedia.org/wiki/Algorithms", title="Fast matches")
    title = Snapshot.objects.create(crawl=crawl, url="https://news.ycombinator.com/item?id=1", title="About Wikipedia")
    config = Snapshot.objects.create(crawl=crawl, url="https://archive.org/details/catalog", config={"nested": ["wikipedia"]})
    scope = Snapshot.objects.filter(pk__in=[host.pk, title.pk, config.pk]).order_by()
    for expression in (
        "meta:wikipedia",
        "meta:wikipedia AND ~title:Fast",
        "(meta:wikipedia AND title:About) OR domain:en.wikipedia.org",
        "~(meta:wikipedia AND domain:archive.org)",
        "(meta:wikipedia OR title:unmatched) AND (meta:catalog OR meta:algorithms)",
    ):
        expected = require(sql_snapshot_search(scope, expression)).order_by("url")
        ids = list(expected.values_list("pk", flat=True))
        ranked = list(SnapshotSearch(scope, expression, streaming=True).stream())
        assert len(ranked) == len(set(ranked)) and set(ranked) == set(ids)
        assert list(SnapshotSearch(scope.order_by("url"), expression, streaming=True).stream()) == ids
    assert list(SnapshotSearch(scope, "meta:wikipedia", streaming=True).stream()) == [host.pk, title.pk, config.pk]


def test_recorded_crawl_edges_are_positive_link_evidence_without_files(crawl):
    parent = Snapshot.objects.create(crawl=crawl, url="https://news.example.org/story")
    child = Snapshot.objects.create(crawl=crawl, url="https://article.example/paper", parent_snapshot=parent)
    scope = Snapshot.objects.all()
    assert list(SnapshotSearch(scope, "linkedfrom:example.org").stream()) == [child.pk]
    assert list(SnapshotSearch(scope, "linksto:article.example").stream()) == [parent.pk]
    assert list(SnapshotSearch(scope, "linkedfrom:example.org AND domain:article.example").stream()) == [child.pk]
    assert not list(SnapshotSearch(scope.exclude(pk=parent.pk), "linkedfrom:example.org").stream())


def test_provider_failure_logs_real_command_and_stderr(crawl, caplog, tmp_path):
    snapshot = Snapshot.objects.create(crawl=crawl, url="https://reports.example/unindexed")
    output(snapshot, "readability/article.txt", "magnetosphere")
    index = tmp_path / "search.sqlite3"
    run_hook(
        snapshot,
        "search_backend_sqlite",
        "--snapshot-id",
        str(snapshot.pk),
        SEARCH_BACKEND_SQLITE_ENABLED="true",
        SEARCH_BACKEND_SQLITE_DB=str(index),
    )
    assert index.stat().st_size > 100
    # Damage a real hook-created index. Its provider must report the SQLite
    # failure while leaving the unreadable document unknown to the host.
    with index.open("r+b") as stream:
        stream.truncate(100)
    config = get_config(overrides={"SEARCH_BACKEND_ENGINE": "sqlite", "SEARCH_BACKEND_SQLITE_DB": str(index)})
    search = SnapshotSearch(Snapshot.objects.filter(pk=snapshot.pk), '"Missing Needle"', config=config)
    assert list(search.stream()) == []
    assert search.partial
    errors = [record for record in caplog.records if "Search provider search_backend_sqlite unavailable" in record.getMessage()]
    assert len(errors) == 1
    assert "search.py" in errors[0].getMessage()
    assert "sqlite3.DatabaseError" in errors[0].getMessage()
    assert errors[0].exc_info


def test_search_reads_stored_index_even_if_archive_is_unmounted(crawl):
    snap = Snapshot.objects.create(crawl=crawl, url="https://example.org/indexed")
    output(snap, "readability/article.txt", "observatory station")
    run_hook(snap, "search_backend_sqlite", "--snapshot-id", str(snap.pk), SEARCH_BACKEND_SQLITE_ENABLED="true")
    (snap.output_dir / "readability/article.txt").write_text("unindexed replacement")
    scope = Snapshot.objects.filter(pk=snap.pk)
    config = get_config(overrides={"SEARCH_BACKEND_ENGINE": "sqlite"})
    for query in ("observatory", "deep:observatory", 'deep:"observatory station"'):
        assert list(SnapshotSearch(scope, query, config=config).stream()) == [snap.pk]
    for query in ("unindexed", "deep:replacement", "deep:^observatory$", 'deep:^"station"$'):
        assert not list(SnapshotSearch(scope, query, config=config).stream())


def test_deep_anchors_match_complete_metadata_and_paths(crawl):
    config = get_config(overrides={"SEARCH_BACKEND_ENGINE": "sqlite"})
    docs = Snapshot.objects.create(crawl=crawl, url="https://docs.djangoproject.com/", title="Django documentation")
    guide = Snapshot.objects.create(crawl=crawl, url="https://docs.djangoproject.com/en/stable/", title="More Django documentation")
    ArchiveResult.objects.create(snapshot=guide, plugin="wget", status="succeeded", output_files={"docs/intro.html": {}})
    scope = Snapshot.objects.filter(pk__in=[docs.pk, guide.pk])
    for query, expected in (
        ('deep:^"Django documentation"$', [docs.pk]),
        ('deep:^"documentation"$', []),
        ("deep:^docs/", [guide.pk]),
        ("deep:^intro.html$", []),
        ("deep:intro.html$", [guide.pk]),
        ("deep:^Django AND documentation", [docs.pk]),
    ):
        assert list(SnapshotSearch(scope, query, config=config).stream()) == expected, query


def test_search_matches_recorded_output_path_without_opening_remote_storage(crawl):
    config = get_config(overrides={"SEARCH_BACKEND_ENGINE": "sqlite"})
    snap = Snapshot.objects.create(crawl=crawl, url="https://reports.example/1")
    ArchiveResult.objects.create(
        snapshot=snap,
        plugin="wget",
        status="succeeded",
        output_files={"papers/Nick:SWEETING.pdf": {"mimetype": "application/pdf"}},
    )
    scope = Snapshot.objects.filter(pk=snap.pk)
    for query in ('deep:"nick:sweeting"', "deep:SWEETING", "deep:sweeting AND domain:reports.example"):
        search = SnapshotSearch(scope, query, config=config)
        assert list(search.stream()) == [snap.pk]
        assert not search.usage
    for query in ("deep:Sweeting", "deep:application", "~deep:sweeting"):
        assert not list(SnapshotSearch(scope, query, config=config).stream())


def test_sqlite_native_rank_explicit_sort_and_quoted_colons(crawl):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    weak = Snapshot.objects.create(id=UUID(int=1), crawl=crawl, url="https://papers.example/a", title="A")
    strong = Snapshot.objects.create(id=UUID(int=2), crawl=crawl, url="https://papers.example/b", title="B")
    unindexed = Snapshot.objects.create(id=UUID(int=3), crawl=crawl, url="https://papers.example/c", title="C")
    for snapshot, article in [
        (weak, "galaxy and " + "many details " * 90),
        (strong, "galaxy galaxy galaxy ABC:DEF"),
    ]:
        output(snapshot, "readability/article.txt", article)
        run_hook(snapshot, "search_backend_sqlite", "--snapshot-id", str(snapshot.pk), SEARCH_BACKEND_SQLITE_ENABLED="true")
    config = get_config(overrides={"SEARCH_BACKEND_ENGINE": "sqlite"})
    scope = Snapshot.objects.filter(pk__in=[weak.pk, strong.pk, unindexed.pk])
    positive = SnapshotSearch(scope, "domain:papers.example galaxy", config=config)
    with CaptureQueriesContext(connection) as queries:
        assert list(positive.stream()) == [strong.pk, weak.pk]
    # The final file pass already knows the index hits. Repeating them
    # alongside the scope would grow every candidate query with the hit set.
    candidates = [q["sql"] for q in queries if '"core_snapshot"."timestamp"' in q["sql"] and 'ORDER BY "core_snapshot"."id"' in q["sql"]]
    assert candidates and all(sql.replace("-", "").count(strong.pk.hex) == 1 for sql in candidates), candidates
    assert list(SnapshotSearch(scope, "galaxy", config=config).stream()) == [strong.pk, weak.pk]
    assert list(SnapshotSearch(scope.order_by("title"), "domain:papers.example galaxy", config=config).stream()) == [weak.pk, strong.pk]
    assert list(SnapshotSearch(scope, '"ABC:DEF"', config=config).stream()) == [strong.pk]
    assert list(SnapshotSearch(scope, '~"ABC:DEF"', config=config).stream()) == [weak.pk]

    # A title match precedes indexed body matches, which retain their BM25 order.
    unindexed.title = "galaxy"
    unindexed.save(update_fields=["title"])
    assert list(SnapshotSearch(scope, "galaxy", config=config).stream()) == [unindexed.pk, strong.pk, weak.pk]
    for query in ("domain:papers.example galaxy", "(galaxy OR title:galaxy) AND domain:papers.example"):
        hits = list(SnapshotSearch(scope, query, config=config).stream())
        assert sorted(hits) == [weak.pk, strong.pk, unindexed.pk]
    assert list(SnapshotSearch(scope.order_by("pk"), "domain:papers.example galaxy", config=config).stream()) == [
        weak.pk,
        strong.pk,
        unindexed.pk,
    ]


@pytest.mark.django_db(transaction=True)
def test_index_results_precede_filename_scan_without_losing_mixed_boolean_matches(crawl):
    rows = [Snapshot.objects.create(crawl=crawl, url=f"https://research.example/{i}") for i in range(6)]
    title, indexed, filename, title_index, path_index, absent = rows
    title.title = "orbit rocket"
    title.save(update_fields=["title"])
    title_index.title = "orbit"
    title_index.save(update_fields=["title"])
    for snap, path in ((filename, "orbit-rocket.pdf"), (path_index, "orbit.pdf")):
        ArchiveResult.objects.create(snapshot=snap, plugin="wget", status="succeeded", output_files={path: {"size": 1}})
    for snap in rows:
        body = "orbit rocket" if snap == indexed else "rocket" if snap in (title_index, path_index) else "unrelated text"
        output(snap, "readability/article.txt", body)
        run_hook(snap, "search_backend_sqlite", "--snapshot-id", str(snap.pk), SEARCH_BACKEND_SQLITE_ENABLED="true")
    scope = Snapshot.objects.filter(pk__in=[snap.pk for snap in rows]).order_by()
    config = get_config(overrides={"SEARCH_BACKEND_ENGINE": "sqlite"})
    for query, expected in (
        ("orbit rocket", rows[:5]),
        ("rocket AND orbit", rows[:5]),
        ("orbit OR rocket", rows[:5]),
        ("orbit OR filetype:pdf", rows[:5]),
        ("filetype:pdf AND rocket", [filename, path_index]),
        ("rocket AND ~filetype:pdf", [title, indexed, title_index]),
        ("orbit AND (rocket OR title:unmatched)", rows[:5]),
        ("(orbit AND rocket) OR url:/5", rows),
        ("rocket AND ~orbit", []),
        ("~orbit AND ~rocket", [absent]),
    ):
        hits = list(SnapshotSearch(scope, query, config=config, streaming=True).stream())
        assert len(hits) == len(set(hits)) and set(hits) == {snap.pk for snap in expected}
        assert list(SnapshotSearch(scope.order_by("pk"), query, config=config, streaming=True).stream()) == sorted(
            snap.pk for snap in expected
        )
        if query in ("orbit rocket", "orbit OR filetype:pdf"):
            # Filename-only discoveries must not hold up native index hits.
            # Mixed filename/index proofs still qualify through the same AND.
            assert hits.index(indexed.pk) < hits.index(filename.pk)

    # A hostname hint does not prove the other word. Even the bounded first
    # metadata probe must defer a JSON-only OR branch until index hits arrive.
    filename.url = "https://orbit.example/file"
    filename.save(update_fields=["url"])
    hits = list(SnapshotSearch(scope, "(orbit rocket) OR filetype:pdf", config=config, streaming=True).stream())
    assert set(hits) == {snap.pk for snap in rows[:5]} and len(hits) == 5
    assert hits.index(indexed.pk) < hits.index(filename.pk)


@pytest.mark.django_db(transaction=True)
def test_stream_resumes_metadata_windows_after_a_full_first_page(crawl):
    # The first window has no matches. The next one exceeds a page; SQL
    # must resume after it without dropping its tail or emitting it twice.
    rows = Snapshot.objects.bulk_create(
        [
            Snapshot(
                id=UUID(int=i + 1),
                crawl=crawl,
                url=f"https://reports.example/{i}",
                timestamp=str(1802000000 + i),
                title="research" if 70 <= i <= 345 else "other",
            )
            for i in range(350)
        ],
    )
    indexed = rows[-1]
    output(indexed, "readability/article.txt", "planetary")
    run_hook(indexed, "search_backend_sqlite", "--snapshot-id", str(indexed.pk), SEARCH_BACKEND_SQLITE_ENABLED="true")
    excluded = rows[99]
    scope = Snapshot.objects.filter(crawl=crawl).exclude(pk=excluded.pk).order_by()
    config = get_config(overrides={"SEARCH_BACKEND_ENGINE": "sqlite"})
    search = SnapshotSearch(scope, "planetary OR title:research", config=config, streaming=True)
    hits = list(search.stream())
    expected = {row.pk for row in rows if row.title == "research" and row.pk != excluded.pk} | {indexed.pk}
    assert set(hits) == expected and len(hits) == len(expected)
    assert not search.usage["bytes"]


@pytest.mark.django_db(transaction=True)
def test_index_hits_do_not_wait_for_late_metadata_matches(crawl):
    # Fill an ordinary SQL page with unrelated rows, then put both kinds of
    # match beyond it. A ready index hit must not wait for a catalog scan.
    Snapshot.objects.bulk_create(
        [Snapshot(crawl=crawl, url=f"https://research.example/paper/{i}", timestamp=str(1803000000 + i)) for i in range(64)],
    )
    indexed = Snapshot.objects.create(crawl=crawl, url="https://research.example/indexed")
    metadata = Snapshot.objects.create(crawl=crawl, url="https://research.example/metadata", title="orbit rocket")
    output(indexed, "readability/article.txt", "orbit rocket")
    run_hook(indexed, "search_backend_sqlite", "--snapshot-id", str(indexed.pk), SEARCH_BACKEND_SQLITE_ENABLED="true")
    config = get_config(overrides={"SEARCH_BACKEND_ENGINE": "sqlite"})
    scope = Snapshot.objects.filter(crawl=crawl).order_by()
    assert list(SnapshotSearch(scope, "orbit rocket", config=config, streaming=True).stream()) == [indexed.pk, metadata.pk]
    assert list(SnapshotSearch(scope.order_by("title"), "orbit rocket", config=config, streaming=True).stream()) == [
        indexed.pk,
        metadata.pk,
    ]


def test_cost_bounds_preserve_sql_operator_boolean_proofs(crawl):
    import math

    from django_abx_search.pagination.paginators import sql_predicate_cost
    from archivebox.search.language import sql_bounds

    title = Snapshot.objects.create(crawl=crawl, url="https://research.example/title", title="orbit")
    configured = Snapshot.objects.create(crawl=crawl, url="https://research.example/config", config={"description": "orbit"})
    filename = Snapshot.objects.create(crawl=crawl, url="https://research.example/file")
    ArchiveResult.objects.create(snapshot=filename, plugin="wget", output_files={"orbit.pdf": {"size": 1}})
    scope = Snapshot.objects.filter(pk__in=[title.pk, configured.pk, filename.pk]).order_by()

    def matches(predicate):
        if isinstance(predicate, bool):
            return set(scope.values_list("pk", flat=True)) if predicate else set()
        return set(scope.filter(predicate).values_list("pk", flat=True))

    for expression in (
        "meta:orbit",
        "~meta:orbit",
        "meta:orbit OR filetype:pdf",
        "meta:orbit AND ~filetype:pdf",
        "~(meta:orbit OR filetype:pdf)",
        "~(meta:orbit AND filetype:pdf)",
        "title:orbit OR filetype:pdf",
        "title:orbit AND ~filetype:pdf",
    ):
        search = SnapshotSearch(scope, expression)
        lower, upper = sql_bounds(search.tree, search.sql, search.evidence, max_cost=(0, math.inf, math.inf))
        complete = set(search.stream())
        assert matches(lower) <= complete <= matches(upper)
        assert sql_predicate_cost(lower)[0] == sql_predicate_cost(upper)[0] == 0
        if expression == "meta:orbit":
            # The operator's title proof survives even though the same operator
            # also searches config JSON. No operator-specific scheduling rule.
            assert matches(lower) == {title.pk}
            assert complete == {title.pk, configured.pk}


def test_json_expression_costs_compose_across_fields(crawl):
    from django.db.models import Exists, OuterRef, Q, TextField
    from django.db.models.expressions import RawSQL

    from django_abx_search.language import sql_predicate_bounds, substring
    from django_abx_search.pagination.paginators import sql_predicate_cost
    from archivebox.search.language import ConfigContains, OutputPathExists

    snapshot = Snapshot.objects.create(crawl=crawl, url="https://research.example/json", config={"nested": {"description": "orbit"}})
    ArchiveResult.objects.create(snapshot=snapshot, plugin="wget", output_files={"orbit.pdf": {"description": "rocket"}})
    scope = Snapshot.objects.filter(pk=snapshot.pk)
    scalar = ConfigContains("config", "orbit")
    values = ConfigContains("output_files", "rocket")
    keys = OutputPathExists("output_files", substring(RawSQL("j.key", (), output_field=TextField()), "orbit"))
    # JSON traversal belongs to expressions, regardless of the owning field or
    # whether the operator searches keys, scalar values, or related rows.
    for expression in (scalar, values, keys):
        assert sql_predicate_cost(expression)[0] == expression.sql_cost[0] > 0
    for expression in (values, keys):
        related = Q(Exists(ArchiveResult.objects.filter(snapshot_id=OuterRef("pk")).filter(expression)))
        predicate = Q(scalar) & related
        assert sql_predicate_cost(predicate)[0] == scalar.sql_cost[0] + expression.sql_cost[0]
        assert list(scope.filter(predicate)) == [snapshot]
        lower, upper = sql_predicate_bounds(predicate, (0, float("inf"), float("inf")), cost=sql_predicate_cost)
        assert lower is False and upper is True
    # A fixed JSON path does not enumerate the document and stays available
    # in the cheap proof even when combined with a recursive JSON predicate.
    direct = Q(config__nested__description="orbit")
    lower, upper = sql_predicate_bounds(direct | Q(scalar), (0, float("inf"), float("inf")), cost=sql_predicate_cost)
    assert list(scope.filter(lower)) == [snapshot]
    assert upper is True


def test_boolean_contradictions_finish_without_index_coverage(crawl):
    snapshot = Snapshot.objects.create(crawl=crawl, url="https://research.example/boolean", title="Unindexed snapshot")
    scope = Snapshot.objects.filter(pk=snapshot.pk)
    for query in ("orbit AND ~orbit", "orbit AND ~(orbit OR rocket)", "(orbit OR rocket) AND ~(rocket OR orbit)"):
        search = SnapshotSearch(scope, query, streaming=True)
        assert list(search.stream()) == []
        # A contradiction is exhaustively false even when this snapshot has
        # never been indexed. Missing coverage must not trigger more I/O.
        assert search.partial is False
        assert not search.exhausted_words
    for query in ("orbit OR ~orbit", "~(orbit AND ~orbit)"):
        search = SnapshotSearch(scope, query, streaming=True)
        assert list(search.stream()) == [snapshot.pk]
        assert search.partial is False
    absorbed = SnapshotSearch(scope, "title:Unindexed OR (title:Unindexed AND absentlexeme)", streaming=True)
    assert absorbed.sql_queryset() is not None
    assert list(absorbed.stream()) == [snapshot.pk]
    assert not absorbed.partial


def test_boolean_reduction_preserves_nested_sql_membership(crawl):
    from itertools import product

    states = {}
    for index, bits in enumerate(product((False, True), repeat=3)):
        row = Snapshot.objects.create(
            crawl=crawl,
            url=f"https://research.example/boolean/{index}",
            title=" ".join(word for word, present in zip(("orbit", "rocket", "plasma"), bits) if present),
        )
        states[row.pk] = bits
    scope = Snapshot.objects.filter(pk__in=states).order_by()
    for query, expected in (
        ("title:orbit AND (~title:orbit OR title:rocket)", lambda a, b, c: a and b),
        ("title:orbit OR (~title:orbit AND title:rocket)", lambda a, b, c: a or b),
        ("~(title:orbit AND title:rocket) AND title:plasma", lambda a, b, c: not (a and b) and c),
        ("~(~title:orbit OR (title:rocket AND ~title:plasma))", lambda a, b, c: a and not (b and not c)),
        ("(title:orbit OR title:rocket) AND ~(title:rocket OR title:orbit)", lambda a, b, c: False),
    ):
        assert set(SnapshotSearch(scope, query, streaming=True).stream()) == {pk for pk, bits in states.items() if expected(*bits)}


def test_related_metadata_proofs_remain_visible_to_cost_bounds(crawl):
    from django.db.models import Q

    from archivebox.search.language import sql_bounds

    crawl.label = "orbit"
    crawl.save(update_fields=["label"])
    snapshot = Snapshot.objects.create(crawl=crawl, url="https://research.example/related-metadata")
    scope = Snapshot.objects.filter(pk=snapshot.pk)
    search = SnapshotSearch(scope, "meta:orbit", streaming=True)
    lower, _ = sql_bounds(search.tree, search.sql, max_cost=(0, float("inf"), float("inf")))
    assert isinstance(lower, Q)
    assert list(scope.filter(lower)) == [snapshot]
    negative = SnapshotSearch(scope, "filetype:epub AND ~meta:orbit", streaming=True)
    _, upper = sql_bounds(negative.tree, negative.sql, max_cost=(0, float("inf"), float("inf")))
    assert isinstance(upper, Q)
    # The related scalar value is sufficient to reject this row, without
    # touching either its config JSON or its archive-result JSON.
    assert not scope.filter(upper).exists()


@pytest.mark.django_db(transaction=True)
def test_independent_sql_conjuncts_preserve_membership_and_order(crawl):
    configured = Snapshot.objects.create(crawl=crawl, url="https://research.example/config", config={"nested": ["orbit"]})
    both = Snapshot.objects.create(crawl=crawl, url="https://research.example/both", config={"nested": ["orbit"]})
    file_only = Snapshot.objects.create(crawl=crawl, url="https://research.example/file-only")
    for snapshot in (both, file_only):
        ArchiveResult.objects.create(snapshot=snapshot, plugin="wget", status="succeeded", output_files={"paper.pdf": {"size": 1}})
    scope = Snapshot.objects.filter(pk__in=[configured.pk, both.pk, file_only.pk])
    for query, expected in (
        ("meta:orbit AND filetype:pdf", {both.pk}),
        ("filetype:pdf AND meta:orbit", {both.pk}),
        ("~meta:orbit AND filetype:pdf", {file_only.pk}),
        ("meta:absentlexeme AND filetype:pdf", set()),
        ("meta:orbit AND (filetype:pdf OR filetype:epub)", {both.pk}),
        ("meta:orbit AND plugins:wget", {both.pk}),
        ("~meta:orbit AND plugins:wget", {file_only.pk}),
        ("meta:orbit AND filetype:pdf AND plugins:wget", {both.pk}),
        ("(meta:orbit AND filetype:pdf) OR (~meta:orbit AND plugins:wget)", {both.pk, file_only.pk}),
        ("(meta:orbit OR meta:absentlexeme) AND ~(filetype:epub OR plugins:pdf)", {configured.pk, both.pk}),
        ("~(meta:orbit OR meta:absentlexeme) AND filetype:pdf", {file_only.pk}),
        ("(meta:orbit AND filetype:epub) OR (meta:absentlexeme AND plugins:wget)", set()),
    ):
        search = SnapshotSearch(scope.order_by(), query, streaming=True)
        result = list(search.stream())
        assert len(result) == len(expected) and set(result) == expected
        assert not search.partial
        assert list(SnapshotSearch(scope.order_by("url"), query, streaming=True).stream()) == list(
            scope.filter(pk__in=expected).order_by("url").values_list("pk", flat=True),
        )


@pytest.mark.django_db(transaction=True)
def test_sql_boolean_stream_continues_beyond_input_and_result_windows(crawl):
    ids, expected, pdfs = [], set(), set()
    for index in range(769):
        word = "orbit" if index % 3 else "plasma"
        extension = "pdf" if index % 5 else "epub"
        plugin = "wget" if index % 2 else "curl"
        snapshot = Snapshot.objects.create(crawl=crawl, url=f"https://research.example/papers/{index}", config={"nested": [word]})
        ArchiveResult.objects.create(snapshot=snapshot, plugin=plugin, status="succeeded", output_files={f"paper.{extension}": {"size": 1}})
        ids.append(snapshot.pk)
        if extension == "pdf":
            pdfs.add(snapshot.pk)
        if (word == "orbit" and extension == "pdf") or (word == "plasma" and plugin == "wget"):
            expected.add(snapshot.pk)
    # Cross several concurrent input windows and output pages: completion of
    # a later range must not lose earlier results or prove unfinished negatives.
    # OR overlap must still emit each ID once, including on the last short page.
    assert len(expected) > 64
    scope = Snapshot.objects.filter(pk__in=ids).order_by()
    query = "(meta:orbit AND filetype:pdf) OR (meta:plasma AND plugins:wget)"
    search = SnapshotSearch(scope, query, streaming=True)
    result = list(search.stream())
    assert len(result) == len(expected) and set(result) == expected
    assert not search.partial
    assert list(SnapshotSearch(scope.order_by("url"), query, streaming=True).stream()) == list(
        scope.filter(pk__in=expected).order_by("url").values_list("pk", flat=True),
    )
    # A single expensive operand must use the same scheduler, and membership
    # outside the caller's permitted scope must never leak through its windows.
    permitted = scope.exclude(pk__in=ids[::7])
    for query, matches in (("filetype:pdf", pdfs), ("~filetype:pdf", set(ids) - pdfs)):
        result = list(SnapshotSearch(permitted, query, streaming=True).stream())
        wanted = matches - set(ids[::7])
        assert len(result) == len(wanted) and set(result) == wanted
    from archivebox.core.models import Tag

    # A posting set larger than a page must retain exact membership when the
    # operator switches from a shared IN query to bounded relation probes.
    tag = Tag.objects.create(name="orbit")
    tag.snapshot_set.add(*ids[::2])
    wanted = (set(ids) - set(ids[::3]) | set(ids[::2])) & pdfs
    result = list(SnapshotSearch(scope, "meta:orbit AND filetype:pdf", streaming=True).stream())
    assert len(result) == len(wanted) and set(result) == wanted


@pytest.mark.django_db(transaction=True)
def test_index_only_sonic_hit_and_unknown_negative(crawl, tmp_path):
    import shlex
    import time

    from abx_plugins.plugins.search_backend_sonic.daemon import get_sonic_supervisord_worker, is_port_listening
    from archivebox.tests.conftest import get_free_port

    port = get_free_port()
    settings = {
        "SEARCH_BACKEND_ENGINE": "sonic",
        "SEARCH_BACKEND_SONIC_ENABLED": "true",
        "SEARCH_BACKEND_SONIC_HOST_NAME": "127.0.0.1",
        "SEARCH_BACKEND_SONIC_PORT": str(port),
        "SEARCH_BACKEND_SONIC_PASSWORD": "search-test",
    }
    worker = get_sonic_supervisord_worker({"DATA_DIR": str(tmp_path), **settings})
    assert worker is not None
    with (tmp_path / "sonic-test.log").open("w") as log:
        daemon = subprocess.Popen(shlex.split(worker["command"]), cwd=worker["directory"], stdout=log, stderr=log)
        try:
            deadline = time.monotonic() + 10
            while not is_port_listening("127.0.0.1", port):
                assert daemon.poll() is None, (tmp_path / "sonic-test.log").read_text()
                assert time.monotonic() < deadline, "Sonic did not reach its test socket"
                time.sleep(0.05)

            hit = Snapshot.objects.create(crawl=crawl, url="https://papers.example/indexed")
            missing = Snapshot.objects.create(crawl=crawl, url="https://papers.example/missing")
            output(hit, "article/content.txt", "interstellar magnetosphere plasma")
            run_hook(hit, "search_backend_sonic", "--snapshot-id", str(hit.pk), **settings)
            # Only Sonic can find this word once the extraction is unavailable.
            (hit.output_dir / "article/content.txt").rename(tmp_path / "indexed-source.txt")
            config = get_config(overrides=settings)
            scope = Snapshot.objects.filter(pk__in=[hit.pk, missing.pk])
            from django.db import connection
            from django.test.utils import CaptureQueriesContext

            stream = SnapshotSearch(scope, "interstellar AND magnetosphere", config=config, streaming=True).stream()
            try:
                with CaptureQueriesContext(connection) as queries:
                    assert next(stream) == hit.pk
                # Both native postings prove the AND. The first hit must not
                # wait for a filename query to rediscover either word.
                assert not any('"output_files"' in query["sql"] for query in queries)
            finally:
                stream.close()
            assert list(SnapshotSearch(scope, "domain:papers.example interstellar", config=config).stream()) == [hit.pk]
            negative = SnapshotSearch(scope, "domain:papers.example ~interstellar", config=config)
            assert list(negative.stream()) == []
            assert negative.partial

            # A word can occur in both a field and the content index. Check
            # Boolean membership when the postings intersect and when they
            # overlap metadata, across both old and page-aware providers.
            missing.title = "magnetosphere"
            missing.save(update_fields=["title"])
            for expr, expected_ids in (
                ("interstellar AND magnetosphere", {hit.pk}),
                ("interstellar AND magnetosphere AND plasma", {hit.pk}),
                ("plasma AND (magnetosphere OR title:unmatched) AND interstellar", {hit.pk}),
                ("interstellar OR magnetosphere", {hit.pk, missing.pk}),
                ("interstellar AND ~title:magnetosphere", {hit.pk}),
            ):
                observed = list(SnapshotSearch(scope, expr, config=config, streaming=True).stream())
                assert len(observed) == len(expected_ids) and set(observed) == expected_ids
            missing.title = ""
            missing.save(update_fields=["title"])

            import sys

            commands = []
            observing = True

            def observe_command(event, args):
                if observing and event == "subprocess.Popen":
                    commands.append(args[1])

            sys.addaudithook(observe_command)
            try:
                sparse = SnapshotSearch(scope.order_by(), "interstellar AND absentlexeme", config=config, streaming=True)
                assert list(sparse.stream()) == []
                assert sparse.partial
            finally:
                observing = False
            # Complete native pages already supplied all available positives.
            # Unknown membership stays unknown without launching another copy
            # of the same index query for every unresolved candidate batch.
            assert not commands

            # A slow disk branch is never required to publish a Boolean result
            # already established by an index or metadata, even when it comes first.
            output(missing, "dom/large.txt", "unrelated " * 550_000 + "diskneedle")
            for expression in (
                "deep:diskneedle OR interstellar",
                "(deep:diskneedle AND title:missing) OR interstellar",
                "(absentlexeme OR interstellar) AND domain:papers.example",
                "interstellar AND magnetosphere",
                "magnetosphere AND (interstellar OR deep:diskneedle)",
                "interstellar AND ~title:missing",
            ):
                plan = SnapshotSearch(scope.order_by(), expression, config=config, streaming=True)
                stream = plan.stream()
                try:
                    assert next(stream) == hit.pk
                    assert plan.usage["bytes"] == 0
                finally:
                    stream.close()
            assert not list(SnapshotSearch(scope.exclude(pk=hit.pk), "magnetosphere AND interstellar", config=config).stream())
            # Neither source alone proves an AND, and a hit outside the
            # active scope never authorizes reading its directory.
            output(hit, "dom/content.txt", "diskneedle")
            plan = SnapshotSearch(scope.order_by(), "interstellar AND deep:diskneedle", config=config, streaming=True)
            stream = plan.stream()
            try:
                assert list(stream) == []
                assert plan.usage["bytes"] == 0
            finally:
                stream.close()

            from concurrent.futures import ThreadPoolExecutor
            from itertools import islice
            import signal
            import threading
            from django.db import connections

            # Stop the real index process mid-test. A slow index must not
            # prevent an independent SQL proof from filling the viewport.
            Snapshot.objects.bulk_create(
                [Snapshot(crawl=crawl, url=f"https://unrelated.example/{i}", timestamp=str(1801000000 + i)) for i in range(64)],
            )
            fast = Snapshot.objects.bulk_create(
                [
                    Snapshot(crawl=crawl, url=f"https://fast.example/{i}", title="screenful", timestamp=str(1800000000 + i))
                    for i in range(70)
                ],
            )
            expected = {row.pk for row in fast}
            for expression in (
                "domain:fast.example OR interstellar",
                "interstellar OR title:screenful",
                "domain:fast.example AND (screenful OR interstellar)",
                "(domain:fast.example AND ~title:missing) OR (interstellar AND deep:tail)",
                "domain:fast.example OR (interstellar AND filetype:pdf)",
                "screenful OR (interstellar AND filetype:epub)",
            ):
                cancelled = threading.Event()

                def screen():
                    try:
                        plan = SnapshotSearch(
                            Snapshot.objects.filter(crawl=crawl).order_by(),
                            expression,
                            config=config,
                            streaming=True,
                            stop_event=cancelled,
                        )
                        stream = plan.stream()
                        try:
                            rows = list(islice(stream, 51))
                            assert plan.usage["bytes"] == 0
                            return rows
                        finally:
                            cancelled.set()
                            stream.close()
                    finally:
                        connections.close_all()

                daemon.send_signal(signal.SIGSTOP)
                with ThreadPoolExecutor(max_workers=1) as pool:
                    result = pool.submit(screen)
                    try:
                        rows = result.result(timeout=3)
                        assert len(set(rows)) == 51 and set(rows) <= expected
                    finally:
                        cancelled.set()
                        daemon.send_signal(signal.SIGCONT)

        finally:
            daemon.terminate()
            daemon.wait(timeout=10)

    # The archive contains this exact word. A configured but now offline
    # index still cannot turn a failed lookup into a positive disk match.
    offline = SnapshotSearch(scope, "diskneedle", config=config)
    assert list(offline.stream()) == []
    assert offline.partial and offline.scan_deadline is None


def test_connected_reverse_links_visit_late_sources_and_manifest_tail(crawl):
    sources = [Snapshot.objects.create(id=UUID(int=i + 1), crawl=crawl, url=f"https://sources.example/{i}") for i in range(15)]
    target = Snapshot.objects.create(crawl=crawl, url="https://late.example/end")
    entry = json.dumps({"url": target.url}) + "\n"
    output(sources[-1], "parse_html_urls/urls.jsonl", (json.dumps({"url": "https://early.example"}) + "\n") * 18000 + entry)
    scope = Snapshot.objects.filter(crawl=crawl)
    assert list(SnapshotSearch(scope, "linkedfrom:sources.example", streaming=True).stream()) == [target.pk]
    assert list(SnapshotSearch(scope, "linksto:late.example", streaming=True).stream()) == [sources[-1].pk]


def test_saved_link_progress_spans_pages_without_counting_the_scope(crawl):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from archivebox.search.interpreter import PAGE_SIZE
    from archivebox.search.progress import SearchProgress

    snapshots = [Snapshot.objects.create(id=UUID(int=i + 1), crawl=crawl, url=f"https://source.example/{i}") for i in range(PAGE_SIZE + 2)]
    for snap in snapshots:
        output(snap, "custom_parser/urls.jsonl", "https://target.example/")
    progress = SearchProgress()
    scope = Snapshot.objects.filter(crawl=crawl).order_by()
    search = SnapshotSearch(scope, "linksto:target.example", streaming=True, progress=progress)
    with CaptureQueriesContext(connection) as queries:
        samples = [(pk, progress.sample()[1]) for pk in search.stream()]
    assert [pk for pk, _ in samples] == [snap.pk for snap in snapshots]
    assert [state["checked"] for _, state in samples] == list(range(1, len(snapshots) + 1))
    assert "total" not in samples[0][1]
    assert samples[-1][1]["total"] == len(snapshots)
    assert not any("COUNT(" in query["sql"].upper() for query in queries)


def test_link_lookup_has_no_snapshot_quota(crawl):
    sources = Snapshot.objects.bulk_create(
        Snapshot(id=UUID(int=i + 1), crawl=crawl, timestamp=str(1803000000 + i), url=f"https://many.example/{i}") for i in range(160)
    )
    target = Snapshot.objects.create(crawl=crawl, url="https://destination.example/story")
    output(sources[-1], "parse_html_urls/urls.jsonl", json.dumps({"url": target.url}) + "\n")
    search = SnapshotSearch(Snapshot.objects.filter(crawl=crawl), "linkedfrom:many.example")
    assert list(search.stream()) == [target.pk]
    assert search.usage["files"] == 1


def test_bounded_link_reader_shares_one_file_budget_across_sources(crawl):
    from archivebox.search.interpreter import DISK_LIMITS

    first = Snapshot.objects.create(crawl=crawl, id=UUID(int=1), url="https://sources.example/first")
    later = Snapshot.objects.create(crawl=crawl, id=UUID(int=2), url="https://sources.example/later")
    known = Snapshot.objects.create(crawl=crawl, url="https://destinations.example/known")
    beyond_budget = Snapshot.objects.create(crawl=crawl, url="https://destinations.example/later")
    for i in range(DISK_LIMITS["files"]):
        output(first, f"parser-{i}/urls.jsonl", json.dumps({"url": known.url}) + "\n")
    output(later, "parser/urls.jsonl", json.dumps({"url": beyond_budget.url}) + "\n")

    search = SnapshotSearch(Snapshot.objects.filter(crawl=crawl), "linkedfrom:sources.example")
    assert list(search.stream()) == [known.pk]
    assert search.partial
    assert search.usage["files"] == DISK_LIMITS["files"]


def test_relevance_orders_domain_url_title_metadata_then_index(crawl):

    ordered = [
        ("https://news.orbit.example/home", "", ""),
        ("https://example.org/path/orbit", "", ""),
        ("https://example.org/story", "An Orbit story", ""),
        ("https://example.org/note", "", "an orbit in a note"),
        ("https://example.org/document", "", ""),
    ]
    snapshots = [
        Snapshot.objects.create(id=UUID(int=100 - n), crawl=crawl, url=url, title=title, notes=notes)
        for n, (url, title, notes) in enumerate(ordered)
    ]
    index_text = snapshots[-1]
    output(index_text, "readability/article.txt", "orbit orbit orbit")
    run_hook(index_text, "search_backend_sqlite", "--snapshot-id", str(index_text.pk), SEARCH_BACKEND_SQLITE_ENABLED="true")
    config = get_config(overrides={"SEARCH_BACKEND_ENGINE": "sqlite"})
    scope = Snapshot.objects.filter(crawl=crawl).order_by()
    for query in ("orbit", "after:2000 orbit", "deep:orbit"):
        assert list(SnapshotSearch(scope, query, config=config, streaming=True).stream()) == [s.pk for s in snapshots]
    assert list(SnapshotSearch(scope.order_by("id"), "orbit", config=config, streaming=True).stream()) == [
        s.pk for s in reversed(snapshots)
    ]


@pytest.fixture(scope="session")
def ripgrep_binary():
    from abx_plugins.plugins.base.utils import load_required_binary_from_config

    binary = load_required_binary_from_config(
        "rg",
        get_plugins_dir() / "search_backend_ripgrep" / "config.json",
        global_config={"RIPGREP_BINARY": "rg"},
        install=True,
    )
    assert binary.loaded_abspath is not None
    return str(binary.loaded_abspath)


def test_scan_is_only_available_without_a_configured_index(crawl, ripgrep_binary):
    from archivebox.plugins.discovery import get_search_backends
    from archivebox.search.backends import get_available_backends, get_backend
    from archivebox.search.config import get_search_mode, get_search_mode_options
    from archivebox.search.query import apply_snapshot_search

    row = Snapshot.objects.create(crawl=crawl, url="https://eligible.example/item")
    other = Snapshot.objects.create(crawl=crawl, url="https://elsewhere.example/item")
    for snap in (row, other):
        output(snap, "singlefile/body.html", "content-only-needle")
    scope = Snapshot.objects.filter(pk=row.pk)
    for engine, sonic, sqlite, expected in (
        ("sonic", True, False, "sonic"),
        ("ripgrep", True, False, "sonic"),
        ("sqlite", False, True, "sqlite"),
        ("ripgrep", False, True, "sqlite"),
        ("sonic", False, False, "ripgrep"),
        ("ripgrep", False, False, "ripgrep"),
    ):
        config = get_config(
            overrides={
                "SEARCH_BACKEND_ENGINE": engine,
                "SEARCH_BACKEND_SONIC_ENABLED": sonic,
                "SEARCH_BACKEND_SQLITE_ENABLED": sqlite,
                "SEARCH_BACKEND_RIPGREP_ENABLED": True,
                "RIPGREP_BINARY": ripgrep_binary,
            },
        )
        assert get_backend(config).name == f"search_backend_{expected}"
        assert set(get_available_backends(config)) == {expected}
        assert ("ripgrep" in get_available_backends(config)) == (expected == "ripgrep")
        assert (get_search_mode("contents:ripgrep", config=config) == "contents:ripgrep") == (expected == "ripgrep")
    assert list(SnapshotSearch(scope, 'domain:eligible.example "content-only-needle"', config=config, streaming=True).stream()) == [row.pk]
    assert list(apply_snapshot_search(scope, "content-only-needle", search_mode="contents:ripgrep", config=config)) == [row]
    disabled = get_config(
        overrides={
            "SEARCH_BACKEND_ENGINE": "ripgrep",
            "SEARCH_BACKEND_SONIC_ENABLED": False,
            "SEARCH_BACKEND_SQLITE_ENABLED": False,
            "SEARCH_BACKEND_RIPGREP_ENABLED": False,
        },
    )
    assert get_backend(disabled) is None
    assert get_available_backends(disabled) == {}
    assert not any(":" in option["value"] for option in get_search_mode_options(disabled))
    for name in get_search_backends():
        forced = f"contents:{name}"
        assert get_search_mode(forced, config=disabled) == "contents"
        assert not list(apply_snapshot_search(scope, "content-only-needle", search_mode=forced, config=disabled))
    assert not list(SnapshotSearch(scope, "content-only-needle", config=disabled).stream())


def test_ripgrep_budget_is_shared_across_pages_and_negation(crawl, ripgrep_binary):
    import time
    from archivebox.search.interpreter import EXTERNAL_SLOTS, SCAN_SECONDS

    config = get_config(
        overrides={
            "SEARCH_BACKEND_ENGINE": "ripgrep",
            "SEARCH_BACKEND_SONIC_ENABLED": False,
            "SEARCH_BACKEND_SQLITE_ENABLED": False,
            "SEARCH_BACKEND_RIPGREP_ENABLED": True,
            "RIPGREP_BINARY": ripgrep_binary,
        },
    )
    scope = Snapshot.objects.filter(crawl=crawl)
    page = Snapshot.objects.create(crawl=crawl, url="https://example.org/page")
    output(page, "dom/article.txt", "unindexed needle")
    # Hold the actual scan slots. Contention must consume the same deadline
    # as reading files, even in a connected stream with multiple operands.
    with EXTERNAL_SLOTS, EXTERNAL_SLOTS:
        search = SnapshotSearch(scope, "needle OR ~missing", config=config, streaming=True)
        started = time.monotonic()
        assert list(search.stream()) == []
        elapsed = time.monotonic() - started
        assert search.partial and not search.usage["files"]
        assert SCAN_SECONDS <= elapsed < SCAN_SECONDS + 1
    # After a request ends, a new query can use the released slots.
    assert list(SnapshotSearch(scope, "needle", config=config, streaming=True).stream()) == [page.pk]
