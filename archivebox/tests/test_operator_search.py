"""Query semantics at the ORM, CLI, HTTP and permission boundaries."""

from archivebox.tests import require, user_manager
import json
from datetime import UTC, datetime
from itertools import permutations
from urllib.parse import urlencode

import pytest
from django.urls import reverse

from archivebox.core.models import ArchiveResult, Snapshot
from archivebox.search.interpreter import SnapshotSearch
from django_abx_search.language import Term
from archivebox.search.language import parse
from archivebox.tests.conftest import WEB_TEST_HOST, run_archivebox_cmd
from archivebox.tests.test_orm_helpers import use_archivebox_db
from archivebox.tests.test_search import consume_streaming_response

pytestmark = pytest.mark.django_db(transaction=True)


def test_url_count_uses_all_matching_visible_snapshots_before_pagination(crawl):
    from archivebox.core.models import Folder
    from archivebox.crawls.models import Crawl

    url = "https://news.ycombinator.com/newest"
    first, second, third = (
        Snapshot.objects.create(url=url, title=title, crawl=Crawl.objects.create(urls=url, created_by=crawl.created_by))
        for title in ("News", "Latest", "Other")
    )
    other = Snapshot.objects.create(url=url + "?next=1", title="News", crawl=crawl)
    scope = Snapshot.objects.all()
    query = "(title:News OR title:Latest) url_count__gt:1 url_count__lte:2"
    search = SnapshotSearch(scope, query)
    assert set(search.stream()) == {first.pk, second.pk}
    assert search.queryset().filter(pk=first.pk).exists()
    assert set(SnapshotSearch(scope, "url_count__gte:3").queryset()) == {first, second, third}
    assert list(SnapshotSearch(scope, "url_count__lt:2").queryset()) == [other]
    folder = Folder.objects.create(name="Redundant Captures", rules={"query": query, "sort": "url"})
    assert set(scope.in_folder(folder.pk)) == {first, second}
    visible = scope.exclude(pk=second.pk)
    assert not visible.in_folder(folder.pk).exists()
    assert not SnapshotSearch(visible, query).queryset().exists()
    assert set(SnapshotSearch(visible, "url_count__exact:2").queryset()) == {first, third}
    assert list(SnapshotSearch(scope, "~url_count__gt:1").queryset()) == [other]
    for invalid in ("url_count__gt:-1", "url_count__gte:abc", "url_count__in:1,2", "title:News OR url_count__gt:1"):
        with pytest.raises(ValueError, match="url_count"):
            SnapshotSearch(scope, invalid)


def test_operator_membership(crawl):
    stamp = datetime(2026, 12, 31, 16, 30, tzinfo=UTC)
    row = Snapshot.objects.create(
        crawl=crawl,
        url="https://solarcity.com/panel",
        title="Solar ABC:DEF report",
        bookmarked_at=stamp,
        status="sealed",
        config={"PERMISSIONS": "public", "description": {"scope": ["LabNote"]}},
    )
    other = Snapshot.objects.create(crawl=crawl, url="https://elsewhere.example/o", title="Solar weekly report")
    row.save_tags(["ABC:DEF", "abc-xyz", "green choice"])
    ArchiveResult.objects.create(snapshot=row, plugin="solar_reader", status="succeeded", output_files={"figure.PDF": {"size": 82}})
    ArchiveResult.objects.create(snapshot=other, plugin="solar_reader", status="failed", output_files={"x.txt": {}})
    scope = Snapshot.objects.filter(pk__in=[row.pk, other.pk])
    for query in (
        'tag:"ABC:DEF" tags:abc,"green choice"',
        'title:"abc:def" AND ~title:weekly',
        "site:SOLARCITY.COM (after:2026 before:2027) bookmarked:2026-12-31",
        "filetype:png,pdf plugins:reader",
        f'permissions:public status:sealed owner:"{crawl.created_by.username}" site:solarcity.com',
        'tags:missing OR (meta:"LabNote" AND ~plugins:other)',
        'title:missing OR tags:abc title:"ABC:DEF"',
    ):
        search = SnapshotSearch(scope, query)
        assert list(search.stream()) == [row.pk], query
        assert not search.partial
    for query in ("tags:Abc", 'title:"Abc:Def"', "filetype:PdF", "meta:LabNOTE", "before:2026 site:solarcity.com"):
        assert not SnapshotSearch(scope, query).queryset().exists(), query
    assert parse('"ABC:DEF"') == Term("literal", "ABC:DEF")
    assert parse('tags:"ABC:DEF"') == Term("tags", "ABC:DEF")
    assert parse(r'tags:"a,b","say \"yes\""') == Term("tags", 'a,b,say "yes"', ("a,b", 'say "yes"'))
    with pytest.raises(ValueError, match="Invalid quoted text"):
        parse('title:"unfinished')
    assert not SnapshotSearch(scope, "meta:LabNote", public=True).queryset().exists()


def test_plugin_alternatives_share_one_result_lookup(crawl):
    from archivebox.core.smart_folders import RuleQuery

    scope = Snapshot.objects.filter(crawl=crawl)
    first = Snapshot.objects.create(crawl=crawl, url="https://www.npr.org/")
    second = Snapshot.objects.create(crawl=crawl, url="https://www.bbc.com/")
    other = Snapshot.objects.create(crawl=crawl, url="https://www.pbs.org/")
    ArchiveResult.objects.create(snapshot=first, plugin="wget", status="succeeded", output_size=4096)
    ArchiveResult.objects.create(snapshot=second, plugin="screenshot", status="succeeded", output_size=1024)
    ArchiveResult.objects.create(snapshot=other, plugin="wget", status="failed", output_size=100)
    ArchiveResult.objects.create(snapshot=other, plugin="title", status="succeeded", output_size=4096)
    a = "archiveresult__wget__status__exact:succeeded"
    b = "archiveresult__screenshot__status__exact:succeeded"
    for query, expected in (
        (f"{a} OR {b}", {first, second}),
        (f"~{a} AND ~{b}", {other}),
        (f"({a} OR {b}) AND domain:bbc.com", {second}),
        ("archiveresult__wget__output_size__gt:2048 OR archiveresult__screenshot__output_size__gt:2048", {first}),
    ):
        predicate = RuleQuery().compile({"query": query})
        assert set(scope.filter(predicate)) == expected
        assert set(SnapshotSearch(scope, query).queryset()) == expected
        assert str(scope.filter(predicate).query).count('FROM "core_archiveresult"') == 1, query
    assert not SnapshotSearch(scope, f"{a} AND {b}").queryset().exists()
    assert set(SnapshotSearch(scope, f"{a} OR ~{b}").queryset()) == {first, other}


def test_domain_prefix_matches_complete_labels_with_ports(crawl):
    scope = Snapshot.objects.filter(crawl=crawl)
    host = Snapshot.objects.create(crawl=crawl, url="https://api.docs.python.org:8443/")
    Snapshot.objects.create(crawl=crawl, url="https://old.api.docs.python.org/")
    Snapshot.objects.create(crawl=crawl, url="https://api.docs2.python.org/")
    query = SnapshotSearch(scope, "domain__istartswith:API.docs.").queryset()
    assert list(query) == [host]
    assert "archivebox_domain_authority" not in str(query.query)
    assert scope.filter(Snapshot.objects.domain_rule_q("istartswith", "api.doc")).count() == 2


def test_plugin_scoped_search(crawl):
    from django.core.exceptions import ValidationError
    from archivebox.core.smart_folders import RuleQuery
    from django_abx_search.pagination.paginators import sql_predicate_cost

    row = Snapshot.objects.create(crawl=crawl, url="https://feeds.npr.org/510282/podcast.xml")
    other = Snapshot.objects.create(crawl=crawl, url="https://feeds.npr.org/510019/podcast.xml")
    for snapshot in (row, other):
        ArchiveResult.objects.create(snapshot=snapshot, plugin="wget", status="succeeded", output_size=80_000_000)
        ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin="ytdlp",
            hook_name="on_Snapshot__31_ytdlp.finite.bg",
            status="succeeded",
            output_size=70_000_000 if snapshot == row else 100,
            output_str="NPR Music" if snapshot == row else "Planet Money",
            output_files={"music.mp3": {"size": 70_000_000}} if snapshot == row else {},
            output_json={"status": 200 if snapshot == row else 429},
        )
    ArchiveResult.objects.create(snapshot=other, plugin="ytdlp", hook_name="on_Snapshot__32_audio", status="failed", output_size=90_000_000)
    scope = Snapshot.objects.filter(crawl=crawl)
    size = "archiveresult__ytdlp__output_size__gt:10MB"
    search = SnapshotSearch(scope, size, streaming=True)
    assert sql_predicate_cost(search.complete_sql_predicate)[:2] == (0, 1)
    assert search.tree in search.indexed_evidence
    assert set(search.stream()) == {row.pk, other.pk}
    assert list(SnapshotSearch(scope, f"{size} AND ~archiveresult__ytdlp__status__exact:failed").stream()) == [row.pk]
    for query in (
        "archiveresult__ytdlp__succeeded__output_size__gt:60MB",
        "archiveresult__ytdlp__on_snapshot__31_ytdlp.finite.bg__output_size__gte:70MB",
        "archiveresult__ytdlp__output_str__icontains:music",
        "archiveresult__ytdlp__output_str__icontains:^NPR",
        'archiveresult__ytdlp__output_str__iregex:"^npr music$"',
        "archiveresult__ytdlp__output_files__has_key:music.mp3",
        "archiveresult__ytdlp__output_json__status__regex:^200$",
    ):
        search = SnapshotSearch(scope, query, streaming=True)
        if "regex:" in query or "has_key:" in query:
            assert sql_predicate_cost(search.complete_sql_predicate)[0] > 0, query
        assert list(search.stream()) == [row.pk], query
        assert list(scope.filter(RuleQuery().compile({"query": query}))) == [row], query
        with pytest.raises(ValueError):
            SnapshotSearch(scope, query, public=True)
    assert set(SnapshotSearch(scope, "plugins:^ytdlp$,dlp$ AND ~plugins:^dlp").stream()) == {row.pk, other.pk}
    assert not SnapshotSearch(scope, "archiveresult__wget__output_str__icontains:music").queryset().exists()
    with pytest.raises(ValidationError):
        SnapshotSearch(scope, "archiveresult__wget__unknown__gt:1")
    with pytest.raises(ValueError):
        SnapshotSearch(scope, "title__iregex:news", public=True)


def test_manifest_search_checks_each_required_plugin_once(crawl):
    from django.db import connection

    paper = Snapshot.objects.create(crawl=crawl, url="https://arxiv.org/pdf/1706.03762")
    other = Snapshot.objects.create(crawl=crawl, url="https://arxiv.org/abs/1706.03762")
    result = ArchiveResult.objects.create(snapshot=paper, plugin="screenshot", status="succeeded", output_files={"paper.PDF": {}})
    ArchiveResult.objects.create(snapshot=other, plugin="screenshot", status="succeeded", output_files={"index.html": {"title": "PDF"}})
    scope = Snapshot.objects.filter(crawl=crawl)
    query = "plugins:screenshot AND filetype:pdf"
    matches = require(SnapshotSearch(scope, query).sql_queryset()).values_list("pk", flat=True)
    assert list(matches) == [paper.pk]
    sql, params = matches.query.sql_with_params()
    assert sql.count('FROM "core_archiveresult"') == 2, sql
    if connection.vendor == "sqlite":
        # An escaped letter need not appear literally in the serialized key.
        assert "%pdf%" in params and "GLOB" in sql
        with connection.cursor() as cursor:
            cursor.execute("UPDATE core_archiveresult SET output_files = %s WHERE id = %s", (r'{"paper.\u0050DF": {}}', result.pk.hex))
    assert list(SnapshotSearch(scope, f"~({query})").stream()) == [other.pk]
    assert set(SnapshotSearch(scope, f"({query}) OR filetype:html").stream()) == {paper.pk, other.pk}


def test_domain_substrings_match_authorities_in_display_order(crawl):
    urls = [
        "https://NEWS.YCombinator.com/item",
        "https://combinator.net/",
        "https://com.ycombinator.news/",
        "https://ycombinator.com:8443/",
        "https://[2001:db8::1]:8080/",
        "https://ycombinator.com@lobste.rs/s/ycombinator.com?domain=ycombinator.com",
        "https://bücher.de/",
        "https://xn--bcher-kva.de/",
    ]
    rows = [Snapshot.objects.create(crawl=crawl, url=url) for url in urls]
    scope = Snapshot.objects.filter(pk__in=[row.pk for row in rows])
    for expr, indices in (
        ("domain:BINATOR", [0, 1, 2, 3]),
        ("site:s.ycomb", [0]),
        ("domain:tor.co", [0, 3]),
        ("domain:com:84", [3]),
        ("domain:db8::1", [4]),
        ("domain:*.ycombinator.com", [0]),
        ("domain:*.ycombinator.com,db8", [0, 4]),
        ("domain:tor.co,db8", [0, 3, 4]),
        ("domain:BÜCHER.DE", [6, 7]),
        ("domain:bÜch", [6, 7]),
        ("domain:XN--BCH", [6, 7]),
        ("domain:news.ycombinator.com:443", []),
        ('domain:"https://news.ycombinator.com/"', []),
        ("domain__exact:ycombinator.com", []),
        ("~(domain:binator OR domain:db8)", [5, 6, 7]),
    ):
        search = SnapshotSearch(scope, expr)
        expected = {rows[i].pk for i in indices}
        assert set(search.queryset().values_list("pk", flat=True)) == expected, expr
        assert set(search.stream()) == expected, expr
    assert not scope.filter(domain="ycombinator.com").exists()


def test_anchored_search_in_queryset_and_stream(crawl):
    docs = Snapshot.objects.create(
        crawl=crawl,
        url="https://docs.djangoproject.com/en/5.2/",
        title="Django documentation",
    )
    release = Snapshot.objects.create(
        crawl=crawl,
        url="https://www.djangoproject.com/download/",
        title="Learn Today: How to make $100 fast!",
    )
    docs.save_tags(["web,notes", "django-release", "python-docs"])
    release.save_tags(["web,notes archive", "django-releases", "learn-python-docs"])
    scope = Snapshot.objects.filter(pk__in=[docs.pk, release.pk])
    for query, expected in (
        ('url:^"https://docs.djangoproject.com/en/5.2/"$', {docs.pk}),
        ('url:^"https://docs.djangoproject.com"$', set()),
        ("url:^docs.djangoproject.com", set()),
        ("url:download/$", {release.pk}),
        ('title:"How to make $"', {release.pk}),
        ('title:^"Django"$', set()),
        ("title:^Django", {docs.pk}),
        ("title:^DJANGO", set()),
        ("title:DOCUMENTATION$", set()),
        ("title__icontains:^DJANGO", set()),
        ("tags:^Python", set()),
        ("title__icontains:documentation$", {docs.pk}),
        ('title__icontains=^"Django documentation"$', {docs.pk}),
        ('tags:^"web,notes"$,release$,^python-"doc"', {docs.pk}),
        ('tags:^"web,notes"$ OR tags:^learn-', {docs.pk, release.pk}),
        ('~(tags:^"web,notes"$ OR tags:release$)', {release.pk}),
        ("tags__name__icontains:^python-", {docs.pk}),
        ("domain:^docs. OR domain:django$", {docs.pk}),
        ("meta:^Django$", set()),
    ):
        assert set(SnapshotSearch(scope, query).queryset().values_list("pk", flat=True)) == expected, query
        assert set(SnapshotSearch(scope, query, streaming=True).stream()) == expected, query


def test_tag_stream_prefers_exact_csv_matches_and_retains_substring_matches(crawl):
    exact = Snapshot.objects.create(crawl=crawl, url="https://lobste.rs/s/exact")
    overlap = Snapshot.objects.create(crawl=crawl, url="https://lobste.rs/s/overlap")
    excluded = Snapshot.objects.create(crawl=crawl, url="https://lobste.rs/s/excluded")
    untagged = Snapshot.objects.create(crawl=crawl, url="https://lobste.rs/s/untagged")
    exact.save_tags(["web,notes", "research", "web,notes archive"])
    overlap.save_tags(["web,notes archive", "research notes", "Research Edition"])
    excluded.save_tags(["web", "notes", "Research Edition"])
    query = 'tags:"web,notes",research'
    scope = Snapshot.objects.filter(pk__in=[exact.pk, overlap.pk, excluded.pk, untagged.pk])
    search = SnapshotSearch(scope, query, streaming=True)
    assert list(search.witnesses(search.indexed_bounds[0])) == [exact.pk]
    assert list(search.stream()) == [exact.pk, overlap.pk]
    assert search.sql_queryset(ranked=True) is not None
    assert set(SnapshotSearch(scope, query).queryset().values_list("pk", flat=True)) == {exact.pk, overlap.pk}

    ordered = scope.order_by("-created_at", "-pk")
    assert list(SnapshotSearch(ordered, query, streaming=True).stream()) == [overlap.pk, exact.pk]
    assert set(SnapshotSearch(scope, f"({query} AND ~tags:Research) OR url:untagged").stream()) == {exact.pk, untagged.pk}
    assert set(SnapshotSearch(scope, f"~({query})").stream()) == {excluded.pk, untagged.pk}
    assert not SnapshotSearch(scope, "tags:missing").queryset().exists()
    assert set(SnapshotSearch(scope, 'tags__name__icontains:"WEB,NOTES"').stream()) == {exact.pk, overlap.pk}
    assert list(SnapshotSearch(scope, 'tags__name__exact:"web,notes" AND ~tags:Research').stream()) == [exact.pk]


def test_filetype_matches_literal_substrings_of_the_final_extension(crawl):
    report = Snapshot.objects.create(crawl=crawl, url="https://arxiv.org/pdf/1706.03762")
    other = Snapshot.objects.create(crawl=crawl, url="https://arxiv.org/abs/1706.03762")
    ArchiveResult.objects.create(
        snapshot=report,
        plugin="wget",
        output_files={"paper/report.PDF": {}, "main.c++": {}, "guide.linK": {}, "settings.ini": {}},
    )
    ArchiveResult.objects.create(snapshot=other, plugin="wget", output_files={"paper.pdf/index": {}, "report.pdf.html": {}})
    scope = Snapshot.objects.filter(pk__in=[report.pk, other.pk])
    for query in ("filetype:^PD", "filetype:DF$", "filetype:^PDF$", "filetype:df", "filetype:zip,DF", 'filetype:"++"'):
        assert list(SnapshotSearch(scope, query).stream()) == [report.pk], query
    for query in ("filetype:^DF", "filetype:PD$", "filetype:^PD$", "filetype:Df", 'filetype:"%"', 'filetype:"."'):
        assert not SnapshotSearch(scope, query).queryset().exists(), query
    from django.db import connection

    if connection.vendor == "sqlite":
        # Python's case folding can match either a Unicode path or a Unicode
        # needle to ASCII. A native prefilter must preserve both directions.
        for query in ("filetype:link", "filetype:ıni"):
            assert list(SnapshotSearch(scope, query).stream()) == [report.pk], query


def test_viewer_filetypes_come_from_their_owning_apps():
    from archivebox.plugins.discovery import get_plugin_apps
    from archivebox.search.language import get_filetypes

    apps = get_plugin_apps()
    for name, owner in (("article", "articlegrid"), ("paper", "pdfgrid"), ("music", "musiclist"), ("podcast", "podcastlist")):
        assert get_filetypes()[name] is apps[owner].FILETYPES[name]


def test_filetype_article_requires_html_and_substantial_text_from_one_successful_extractor(crawl, django_assert_num_queries):
    from archivebox.core.list_results_util import snapshot_selected_results
    from archivebox.plugins.discovery import get_plugin_catalog

    both = Snapshot.objects.create(crawl=crawl, url="https://www.w3.org/TR/WCAG22/")
    fallback = Snapshot.objects.create(crawl=crawl, url="https://www.w3.org/TR/WCAG21/")
    other = Snapshot.objects.create(crawl=crawl, url="https://www.w3.org/TR/WCAG20/")
    failed = Snapshot.objects.create(crawl=crawl, url="https://www.w3.org/TR/WCAG10/")
    wiki = Snapshot.objects.create(crawl=crawl, url="https://en.wikipedia.org/wiki/Web_archiving")
    ArchiveResult.objects.create(
        snapshot=wiki,
        plugin="mediawiki",
        status="succeeded",
        output_str="mediawiki/Article.jsonld",
        output_files={"Article.jsonld": {"size": 2200}, "content.html": {"size": 2010}, "content.txt": {"size": 1500}},
    )
    for snapshot, plugin, status, html, text in (
        (both, "defuddle", "succeeded", 9000, 5200),
        (both, "readability", "succeeded", 3000, 500),
        (fallback, "readability", "succeeded", 9000, 25),
        (fallback, "defuddle", "succeeded", 3100, 1200),
        (other, "readability", "succeeded", 0, 1000),
        (other, "defuddle", "succeeded", 8800, 499),
        (other, "mercury", "succeeded", 8800, 4000),
        (failed, "readability", "failed", 8800, 4000),
        (failed, "defuddle", "succeeded", 8800, None),
    ):
        ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin=plugin,
            status=status,
            output_str=f"{plugin}/content.html",
            output_files={"content.html": {"size": html}, "content.txt": {"size": text}},
        )
    scope = Snapshot.objects.filter(pk__in=[both.pk, fallback.pk, other.pk, failed.pk, wiki.pk])
    # An archive may contain results from a provider that isn't installed.
    # Its files alone cannot make it a selectable article renderer.
    readers = {both.pk: "readability/content.html", fallback.pk: "defuddle/content.html"}
    rejected = {other.pk, failed.pk}
    if "mediawiki" in get_plugin_catalog():
        readers[wiki.pk] = "mediawiki/Article.jsonld"
    else:
        rejected.add(wiki.pk)
    for query, expected in (("filetype:article", set(readers)), ("~filetype:article", rejected)):
        search = SnapshotSearch(scope, query)
        assert set(search.queryset().values_list("pk", flat=True)) == expected
        assert set(search.stream()) == expected
    with django_assert_num_queries(1):
        articles = snapshot_selected_results([both, fallback, other, failed, wiki], filetype="article")
        assert {pk: result.embed_path() for pk, result in articles.items()} == readers


def test_filetype_video_matches_video_outputs_across_plugins(crawl, django_assert_num_queries):
    from archivebox.core.list_results_util import snapshot_output_files
    from archivebox.plugins.cards import file_references

    movie = Snapshot.objects.create(crawl=crawl, url="https://media.w3.org/2010/05/bunny/trailer.mp4")
    clip = Snapshot.objects.create(crawl=crawl, url="https://interactive-examples.mdn.mozilla.net/media/cc0-videos/flower.webm")
    stream = Snapshot.objects.create(crawl=crawl, url="https://media.w3.org/2010/05/sintel/trailer.webm")
    other = Snapshot.objects.create(crawl=crawl, url="https://www.w3.org/TR/media-frags/")
    ArchiveResult.objects.create(snapshot=movie, plugin="wget", output_files={"trailer.MP4": {"size": 120}})
    ArchiveResult.objects.create(snapshot=movie, plugin="staticfile", output_files={"copy.mov": {"size": "40"}, "cover.png": {"size": 500}})
    ArchiveResult.objects.create(snapshot=clip, plugin="staticfile", output_files={"flower #1.webm": {"size": 240, "root_relative": True}})
    ArchiveResult.objects.create(snapshot=stream, plugin="wget", output_files={"sintel": {"mimetype": "video/webm"}})
    ArchiveResult.objects.create(
        snapshot=other,
        plugin="wget",
        output_files={"movie.mp4.part": {}, "clip.webm/index.html": {}, "notes.mp4a": {}, "audio.m4a": {}, "empty.mp4": {"size": 0}},
    )
    scope = Snapshot.objects.filter(pk__in=[movie.pk, clip.pk, stream.pk, other.pk])
    videos = {movie.pk, clip.pk, stream.pk}
    for query, expected in (
        ("filetype:video", videos),
        ("~filetype:video", {other.pk}),
        ("filetype:video,html", videos | {other.pk}),
    ):
        search = SnapshotSearch(scope, query)
        assert set(search.queryset().values_list("pk", flat=True)) == expected
        assert set(search.stream()) == expected

    # Only transfer the matching entries for this page, in the order supplied.
    with django_assert_num_queries(1):
        assert snapshot_output_files([stream, clip, movie, other], filetype="video") == [
            (stream, {"wget/sintel": {"mimetype": "video/webm"}}),
            (clip, {"flower #1.webm": {"size": 240, "root_relative": True}}),
            (movie, {"wget/trailer.MP4": {"size": 120}, "staticfile/copy.mov": {"size": 40}}),
            (other, {}),
        ]

    # A single-card preview must pick the same first playable file as the
    # complete viewer, including the path tie-break on equal byte sizes.
    clips = {"z.mp4": {"size": "120"}, "a #1.webm": {"size": 120}, "../outside.mov": {"size": 999}, "empty.mp4": {"size": 0}}
    preview = list(file_references(movie, clips, {}, largest_only=True))
    assert preview == sorted(file_references(movie, clips, {}), key=lambda item: (-item["size"], item["path"]))[:1]
    assert preview[0]["url"].endswith("a%20%231.webm")


def test_nested_sql_predicates_keep_membership_across_operand_orders(crawl):
    match = Snapshot.objects.create(
        crawl=crawl,
        url="https://sqlite.org/optoverview.html",
        title="Query planner",
        config={"guide": "manual"},
    )
    other = Snapshot.objects.create(crawl=crawl, url="https://lucene.apache.org/core/", title="Iterator API")
    match.save_tags(["database"])
    ArchiveResult.objects.create(snapshot=match, plugin="wget", status="succeeded", output_files={"manual.html": {}})
    scope = Snapshot.objects.filter(pk__in=[match.pk, other.pk]).order_by("pk")
    terms = ("meta:manual", "filetype:html", "tags:data", "title:query", "after:2000")

    for a, b, c, d, e in list(permutations(terms))[::11]:
        # Re-parenthesizing the same conjunction must still allow the scalar
        # date comparison to short-circuit the correlated manifest lookup.
        conjunction = f"({a} AND ({b} AND {c})) AND ({d} AND {e})"
        search = SnapshotSearch(scope, conjunction)
        ids = require(search.sql_queryset()).values_list("pk", flat=True)
        assert list(ids) == [match.pk]
        sql, _ = ids.query.sql_with_params()
        assert sql.index("bookmarked_at") < sql.index("core_archiveresult")
        complement = SnapshotSearch(scope, f"~(({conjunction}) OR domain:sqlite.org)")
        assert list(complement.stream()) == [other.pk]


def test_grouped_domain_and_tag_alternatives_on_known_snapshots(crawl):
    from django.db.models import Exists, OuterRef

    host = Snapshot.objects.create(crawl=crawl, url="https://sqlite.org/queryplanner.html")
    tagged = Snapshot.objects.create(crawl=crawl, url="https://www.postgresql.org/docs/current/")
    tagged.save_tags(["Query,Plan", "relational"])
    excluded = Snapshot.objects.create(crawl=crawl, url="https://www.python.org/")
    excluded.save_tags(["relational"])
    scope = Snapshot.objects.filter(pk__in=[host.pk, tagged.pk, excluded.pk])
    expressions = {
        'domain:lite OR (tags:"Query,Plan" OR domain:absent OR tags:missing)': {host.pk, tagged.pk},
        '~(domain:lite OR (tags:"Query,Plan",relational OR domain:absent OR tags:missing))': {excluded.pk},
    }
    for expr, expected in expressions.items():
        matches = SnapshotSearch(scope, expr).sql_queryset()
        assert matches is not None
        assert set(matches.values_list("pk", flat=True)) == expected
        candidate = matches.filter(pk=OuterRef("pk"))
        setattr(candidate.query, "_candidate_row", True)
        probe = scope.filter(Exists(candidate))
        assert set(probe.values_list("pk", flat=True)) == expected
        assert str(matches.query).count("SELECT DISTINCT") == 1
        assert "SELECT DISTINCT" not in str(probe.query)


def test_public_search_scope_completion_and_invalid_query(client, crawl):
    from archivebox.machine.models import Machine

    Machine.from_json({"config": {"PUBLIC_INDEX": True}})
    visible = Snapshot.objects.create(crawl=crawl, url="https://solarcity.com/public", title="Study", config={"PERMISSIONS": "public"})
    private = Snapshot.objects.create(crawl=crawl, url="https://solarcity.com/private", title="Study", config={"PERMISSIONS": "private"})
    visible.save_tags(["solar-public"])
    private.save_tags(["solar-private"])
    suggestions = client.get(reverse("search-suggestions"), {"operator": "tags", "prefix": "solar"}, HTTP_HOST=WEB_TEST_HOST)
    assert suggestions.json()["values"] == ["solar-public"]
    for key in ("site", "domain"):
        response = client.get(reverse("search-suggestions"), {"operator": key, "prefix": "SOLAR"}, HTTP_HOST=WEB_TEST_HOST)
        assert response.json()["values"] == ["solarcity.com"]
    params = {"q": "title:study", "tag": str(visible.tags.get().pk)}
    path = reverse("public-index")
    result = client.get(
        reverse("public-search-stream"),
        {**params, "search_url": path + "?" + urlencode(params)},
        HTTP_HOST=WEB_TEST_HOST,
        headers={"X-ArchiveBox-Search-Page": "first"},
    )
    assert consume_streaming_response(result).splitlines()[-1].strip() == b"1"
    page = client.get(path, params, HTTP_HOST=WEB_TEST_HOST, headers={"X-ArchiveBox-Search-Page": result["X-ArchiveBox-Search-Page"]})
    assert [r.pk for r in page.context["object_list"]] == [visible.pk]
    for query in ('tags:"broken', "config__has_key:secret"):
        result = client.get(reverse("public-search-stream"), {"q": query}, HTTP_HOST=WEB_TEST_HOST)
        assert result.status_code == 400


def test_rest_search_and_validation(client, api_headers, crawl):
    snap = Snapshot.objects.create(crawl=crawl, url="https://solarcity.com/a", title="Solar Panel Field Guide")
    snap.save_tags(["solar-2026"])
    Snapshot.objects.create(crawl=crawl, url="https://solarcity.com/b", title="Atlas")
    url = "/api/v1/core/snapshots"
    res = client.get(url, {"search": 'tag:solar site:solarcity.com (title:"Solar Panel" OR title:missing)'}, **api_headers)
    assert res.status_code == 200, res.content
    assert [item["id"].replace("-", "") for item in res.json()["items"]] == [snap.pk.hex]
    unresolved = client.get(url, {"search": 'domain:solarcity.com deep:"unavailable artifact"'}, **api_headers)
    assert unresolved.status_code == 200, unresolved.content
    assert unresolved["X-ArchiveBox-Search-Partial"] == "1"
    assert unresolved.json()["items"] == []
    assert client.get(url, {"search": "(site:solarcity.com"}, **api_headers).status_code == 400


def test_cli_query_and_explicit_sort(initialized_archive):
    from archivebox.crawls.models import Crawl

    with use_archivebox_db(initialized_archive):
        owner = user_manager().create_user(username="operator-cli")
        crawl = Crawl.objects.create(urls="https://solarcity.com/", created_by=owner)
        for title in ["Atlas", "Panels"]:
            snap = Snapshot.objects.create(crawl=crawl, url="https://solarcity.com/" + title, title=title)
            snap.save_tags(["solar-study"])
        Snapshot.objects.create(crawl=crawl, url="https://other.example", title="Panels")
    for cmd in ["list", "search"]:
        result = run_archivebox_cmd(
            [cmd, "tag:solar AND (title:Atlas OR title:Panels)", "--sort", "-title", "--json"],
            cwd=initialized_archive,
        )
        assert result.returncode == 0, result.stderr
        assert [obj["title"] for obj in json.loads(result.stdout)] == ["Panels", "Atlas"]


def test_folder_search_uses_tree_membership_and_public_picker(client, crawl):
    from django.core.exceptions import ValidationError
    from archivebox.core.models import Folder
    from archivebox.core.smart_folders import RuleQuery
    from archivebox.machine.models import Machine

    Machine.from_json({"config": {"PUBLIC_INDEX": True}})
    parent = Folder.objects.create(name="Papers")
    child = Folder.objects.create(name="Some folder name", parent=parent)
    hidden = Folder.objects.create(name="Private research", permissions="private")
    row = Snapshot.objects.create(
        crawl=crawl,
        folder=child,
        title="Study",
        url="https://example.org/paper",
        config={"PERMISSIONS": "public"},
    )
    Snapshot.objects.create(crawl=crawl, folder=hidden, title="Diary", url="https://example.org/private", config={"PERMISSIONS": "private"})
    smart = Folder.objects.create(name="Recent studies", rules={"query": 'folder:"Some folder name" AND title:Study', "limit": 1})
    for value in [child.name, "Papers / Some folder name", parent.name, smart.name, str(child.pk)]:
        plan = SnapshotSearch(Snapshot.objects.all(), f'folder:"{value}"')
        assert list(require(plan.sql_queryset()).values_list("pk", flat=True)) == [row.pk]
    assert list(SnapshotSearch(Snapshot.objects.all(), 'folder:^"Some folder name"$').stream()) == [row.pk]
    assert not SnapshotSearch(Snapshot.objects.all(), 'folder:^"Some folder"$').queryset().exists()
    choices = client.get(reverse("search-suggestions"), {"operator": "folder"}, HTTP_HOST=WEB_TEST_HOST).json()["values"]
    assert "Papers / Some folder name" in choices and smart.name in choices and hidden.name not in choices
    with pytest.raises(ValidationError, match="cycle"):
        RuleQuery().compile({"query": 'folder:"Recent studies"'}, stack=(str(smart.pk),))


def test_hostname_page_probes_only_the_selected_rows(crawl):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from django_abx_search.pagination.paginators import queryset_page

    fragments = "solar sun energy grid battery power electric inverter photovoltaic storage charge panel".split()
    hosts = ["unmatched.example"] + [f"{part}.example" for part in fragments]
    rows = [Snapshot.objects.create(crawl=crawl, url=f"https://{hosts[index % len(hosts)]}/{index}") for index in range(28)]
    scope = Snapshot.objects.order_by("-created_at", "-pk").values_list("pk", flat=True)
    query = SnapshotSearch(scope, " OR ".join(f"domain:{part}" for part in fragments)).sql_queryset()
    expected = [row.pk for index, row in reversed(list(enumerate(rows))) if index % len(hosts)]
    assert query is not None
    assert list(query.all()) == expected
    with CaptureQueriesContext(connection) as queries:
        assert queryset_page(query, base_queryset=scope, start=0, size=3) == expected[:3]
    assert queryset_page(query, base_queryset=scope, start=3, size=3) == expected[3:6]
    assert query.count() == len(expected)
    if connection.vendor == "sqlite":
        assert queries
        assert all("SELECT DISTINCT" not in statement["sql"] for statement in queries)


def test_podcast_links_and_episode_numbers_in_audio_views(crawl):
    from archivebox.core.list_results_util import snapshot_output_files

    captures = (
        (
            "https://overcast.fm/+pyUEFYNOc",
            "Impartiality — Connection Course Series #3 — The Art of Accomplishment — Overcast",
            "Impartiality.mp3",
        ),
        ("https://selfhosted.show/30", "Self-Hosted 30: Automation Entropy Factor", "Automation_Entropy_Factor.mp3"),
        ("https://www.thisamericanlife.org/513/129-cars", "Episode #513: 129 Cars", "129_Cars.mp3"),
        ("https://www.thisamericanlife.org/", "This American Life", "Ep._513_-_129_Cars.mp3"),
    )
    snapshots = []
    for url, title, filename in captures:
        snapshot = Snapshot.objects.create(crawl=crawl, url=url, title=title)
        ArchiveResult.objects.create(snapshot=snapshot, plugin="ytdlp", status="succeeded", output_files={filename: {"size": 500000}})
        snapshots.append(snapshot)
    scope = Snapshot.objects.filter(pk__in=[obj.pk for obj in snapshots])
    assert set(SnapshotSearch(scope, "filetype:podcast").stream()) == {obj.pk for obj in snapshots}
    assert not SnapshotSearch(scope, "filetype:music").queryset().exists()
    assert [list(files) for _, files in snapshot_output_files(snapshots, filetype="podcast")] == [
        [f"ytdlp/{name}"] for _, _, name in captures
    ]


def test_saved_audio_and_papers_match_the_same_files_in_search_and_views(crawl):
    from archivebox.core.list_results_util import snapshot_output_files

    def saved(url, plugin, files):
        snapshot = Snapshot.objects.create(crawl=crawl, url=url)
        ArchiveResult.objects.create(snapshot=snapshot, plugin=plugin, output_files=files, status="succeeded")
        return snapshot

    audio = {"size": 117804218, "mimetype": "audio/mpeg"}
    mix = saved("https://datashat.net/music_for_programming_80-nicolas_tilly.mp3", "ytdlp", {"mix.mp3": audio})
    song = saved("https://open.spotify.com/track/5CQ30WqJwcep0pYcV4AMNc", "ytdlp", {"Podcast.mp3": audio})
    episode = saved("https://open.spotify.com/episode/0t3NFoql3jFVlFW5iTWfIN", "ytdlp", {"audio": audio})
    feed = saved("https://feeds.npr.org/510289/podcast.xml", "podcast_archiver", {"episodes/Planet Money/show.mp3": audio})
    playlist = saved(
        "https://music.youtube.com/",
        "ytdlp",
        {"Podcast episode 1.m4a": audio, "song.flac": audio, "intro.mp3": {"size": 150000}},
    )
    paper = saved("https://arxiv.org/pdf/1706.03762", "papersdl", {"first.PDF": {"size": 45}, "second": {"mimetype": "application/pdf"}})
    other = saved("https://www.w3.org/", "pdf", {"output.pdf": {"size": 1234}})
    ArchiveResult.objects.create(
        snapshot=other,
        plugin="ytdlp",
        status="succeeded",
        output_files={"tiny.mp3": {"size": 3}, "cover.jpg": {"size": 800000}},
    )
    ArchiveResult.objects.create(
        snapshot=other,
        plugin="wget",
        status="succeeded",
        output_files={"song.mp3": audio, "error.pdf": {"mimetype": "text/html"}},
    )
    snapshots = [mix, song, episode, feed, playlist, paper, other]
    scope = Snapshot.objects.filter(pk__in=[obj.pk for obj in snapshots])
    for kind, expected in (
        ("music", {mix: {"ytdlp/mix.mp3"}, song: {"ytdlp/Podcast.mp3"}, playlist: {"ytdlp/song.flac"}}),
        (
            "podcast",
            {
                episode: {"ytdlp/audio"},
                feed: {"podcast_archiver/episodes/Planet Money/show.mp3"},
                playlist: {"ytdlp/Podcast episode 1.m4a"},
            },
        ),
        ("paper", {paper: {"papersdl/first.PDF", "papersdl/second"}}),
    ):
        search = SnapshotSearch(scope, f"filetype:{kind}")
        assert set(search.stream()) == {obj.pk for obj in expected}
        assert set(search.queryset()) == set(expected)
        assert {obj: set(files) for obj, files in snapshot_output_files(snapshots, filetype=kind) if files} == expected

    # Feed episodes can be much smaller than songs or DJ sets. The Podcasts
    # preset should accept both sources without using size as a proxy.
    short = saved("https://feeds.npr.org/510325/podcast.xml", "podcast_archiver", {"episodes/short.mp3": {"size": 10219572}})
    # Plugin success alone must not match if only the episode metadata remains.
    metadata_only = saved(
        "https://feeds.npr.org/510298/podcast.xml",
        "podcast_archiver",
        {"episodes/show.info.json": {"mimetype": "application/json"}},
    )
    scope = Snapshot.objects.filter(pk__in=[obj.pk for obj in [*snapshots, short, metadata_only]])
    podcasts = SnapshotSearch(scope, "filetype:podcast")
    assert set(podcasts.queryset()) == {episode, feed, playlist, short}
    assert set(podcasts.stream()) == {episode.pk, feed.pk, playlist.pk, short.pk}
