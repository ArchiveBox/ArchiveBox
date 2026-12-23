import json
from datetime import UTC, datetime

import pytest
from django.urls import reverse
from django.utils import timezone

from archivebox.core.models import ArchiveResult, Folder, Snapshot, Tag
from archivebox.crawls.models import Crawl
from archivebox.tests.conftest import ADMIN_TEST_HOST, run_archivebox_cmd


@pytest.mark.django_db
def test_default_smart_folders(admin_user):
    roots = list(Folder.objects.filter(parent=None))
    assert [root.name for root in roots] == ["📥 Inbox", "⭐️ Favorites", "🗂️ Media Types", "Sizes", "Years"]
    inbox, favorites, media, sizes, years = roots
    assert all(folder.is_container for folder in (media, sizes, years))
    assert list(media.children.values_list("name", flat=True)) == [
        "📰 News",
        "🎥 Videos",
        "🎵 Music",
        "🎙️ Podcasts",
        "📄 PDFs",
        "📖 Articles",
        "💬 Social Media",
        "✉️ Email & Calendar",
        "👾 Developer",
    ]
    assert list(sizes.children.values_list("name", flat=True)) == [">1GB", ">250mb", ">50mb", ">20mb", "<1mb"]
    year = timezone.now().year
    assert list(years.children.values_list("name", flat=True)) == [str(year - i) for i in range(5)]
    crawl = Crawl.objects.create(urls="https://news.ycombinator.com/", created_by=admin_user)

    timestamps = iter(range(1700000000, 1700000010))

    def saved(url, size=0, age=0):
        return Snapshot.objects.create(
            url=url,
            timestamp=str(next(timestamps)),
            crawl=crawl,
            output_size=size,
            bookmarked_at=datetime(year - age, 1, 1, tzinfo=UTC),
        )

    discussion = saved("https://news.ycombinator.com/item?id=50900902", 250_000_000, 4)
    discussion.tags.add(Tag.objects.create(name="⭐️"))
    article = saved("https://www.reuters.com/world/", 1_000_000_000, 5)
    video = saved("https://www.youtube.com/watch?v=jNQXAC9IVRw", 50_000_000)
    small = saved("https://vimeo.com/76979871", 49_999_999)
    code = saved("https://github.com/ArchiveBox/ArchiveBox/releases?search=news")
    reader = saved("https://github.com/nextcloud/news")
    mail = saved("https://mail.google.com/")
    other = saved("https://www.cockroachlabs.com/blog/source-code-protection/", 20_000_000)
    ArchiveResult.objects.bulk_create(
        [
            ArchiveResult(snapshot=other, plugin="readability", status="succeeded"),
            ArchiveResult(snapshot=article, plugin="ytdlp", status="succeeded", output_files={"report.mp4": {"size": 1000000}}),
            ArchiveResult(snapshot=video, plugin="ytdlp", status="succeeded", output_files={"zoo.mp4": {"size": 2000000}}),
            ArchiveResult(snapshot=discussion, plugin="ytdlp", status="failed"),
            ArchiveResult(snapshot=small, plugin="calendar", status="succeeded"),
            ArchiveResult(snapshot=video, plugin="packageregistry", status="succeeded"),
        ],
    )

    def matches(folder):
        return set(Folder.select_snapshots(Snapshot.objects.all(), folder.pk))

    assert matches(favorites) == {discussion}
    assert matches(inbox) == set(Snapshot.objects.all())
    assert [matches(folder) for folder in media.children.all()] == [
        {discussion, article, other},
        {video, article},
        set(),
        set(),
        set(),
        set(),
        {discussion, video, small},
        {mail, small},
        {code, reader, video},
    ]
    assert matches(media) == set(Snapshot.objects.all())
    assert [matches(folder) for folder in sizes.children.all()] == [
        {article},
        {discussion},
        {article, discussion, video},
        {article, discussion, video, small, other},
        {code, reader, mail},
    ]
    assert matches(years.children.get(name=str(year - 4))) == {discussion}
    assert matches(years) == set(Snapshot.objects.all()) - {article}


@pytest.mark.django_db
def test_media_folders_open_their_viewers(admin_client, crawl):
    media = Folder.objects.get(name="🗂️ Media Types")
    cases = [
        ("🎥 Videos", "vidgrid", "https://media.w3.org/2010/05/bunny/trailer.mp4", "staticfile", {"trailer.mp4": {"size": 820000}}),
        ("🎵 Music", "musiclist", "https://tycho.bandcamp.com/album/awake", "ytdlp", {"Awake.flac": {"size": 210000}}),
        ("🎙️ Podcasts", "podcastlist", "https://feeds.npr.org/510289/podcast.xml", "podcast_archiver", {"show.mp3": {"size": 10219572}}),
        ("📄 PDFs", "pdfgrid", "https://arxiv.org/pdf/1706.03762", "papersdl", {"paper.pdf": {"size": 124000}}),
        (
            "📖 Articles",
            "articlegrid",
            "https://www.w3.org/TR/WCAG22/",
            "defuddle",
            {"content.html": {"size": 9000}, "content.txt": {"size": 5200}},
        ),
    ]
    expected = {}
    for name, viewer, url, plugin, files in cases:
        snapshot = Snapshot.objects.create(crawl=crawl, url=url)
        ArchiveResult.objects.create(snapshot=snapshot, plugin=plugin, status="succeeded", output_files=files)
        expected[name] = viewer, snapshot

    for name, (viewer, snapshot) in expected.items():
        folder = media.children.get(name=name)
        assert folder.rules == {"viewer": viewer}
        page = admin_client.get(reverse("admin:core_snapshot_changelist"), {"folder": folder.pk}, HTTP_HOST=ADMIN_TEST_HOST)
        assert page.status_code == 200
        assert page.context["cl"].snapshot_view == viewer
        assert page.context["cl"].query == ""
        assert page.context["cl"].result_list == [snapshot]


@pytest.mark.django_db
def test_social_media_folder(admin_client, crawl):
    from archivebox.plugins.discovery import get_snapshot_list_views

    folder = Folder.objects.get(name="💬 Social Media")
    assert folder.rules["viewer"] == "sociallist"
    snapshot = Snapshot.objects.create(
        crawl=crawl,
        url="https://arstechnica.com/civis/threads/watch-militarized-microbes-use-some-sophisticated-weapons-to-snare-prey.1380035/",
    )
    ArchiveResult.objects.create(snapshot=snapshot, plugin="forumdl", status="succeeded", output_files={"forum.jsonl": {"size": 3400}})
    Snapshot.objects.create(crawl=crawl, url="https://arstechnica.com/")
    page = admin_client.get(reverse("admin:core_snapshot_changelist"), {"folder": folder.pk}, HTTP_HOST=ADMIN_TEST_HOST)
    assert page.status_code == 200
    installed = "sociallist" in get_snapshot_list_views()
    assert ("query" in folder.rules) == (not installed)
    assert page.context["cl"].snapshot_view == ("sociallist" if installed else "list")
    assert page.context["cl"].query == ""
    assert page.context["cl"].result_list == [snapshot]


def test_init_preserves_deleted_and_edited_folders(initialized_archive):
    def run(*args):
        return run_archivebox_cmd(list(args), cwd=initialized_archive, check=True).stdout

    def folders():
        return {row["name"]: row for row in json.loads(run("folder", "list", "--format=json"))}

    initial = folders()
    run("folder", "delete", initial["📰 News"]["id"], "--yes")
    run("folder", "update", initial["⭐️ Favorites"]["id"], "--data", '{"name":"Starred"}')
    before = folders()
    assert "📰 News" not in before
    assert before["Starred"]["id"] == initial["⭐️ Favorites"]["id"]
    run("init", "--quick")
    assert folders() == before
