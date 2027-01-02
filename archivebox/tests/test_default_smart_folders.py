import json
from archivebox.tests import require
from datetime import UTC, datetime

import pytest
from django.urls import reverse
from django.utils import timezone

from archivebox.core.models import ArchiveResult, Folder, Snapshot, Tag
from archivebox.crawls.models import Crawl
from archivebox.misc.db import migration_lock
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
        "💬 Discussions",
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
            *(
                ArchiveResult(
                    snapshot=obj,
                    plugin="comments",
                    status="succeeded",
                    output_files={"SocialMediaPosting.jsonld": {"size": 3400}},
                )
                for obj in (discussion, video, small)
            ),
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
def test_email_and_calendar_matches_providers_and_successful_captures(crawl):
    folder = Folder.objects.get(name="✉️ Email & Calendar")
    gmail = Snapshot.objects.create(crawl=crawl, url="https://mail.google.com/mail/u/0/")
    webmail = Snapshot.objects.create(crawl=crawl, url="https://mail.archive.org/")
    calendar = Snapshot.objects.create(crawl=crawl, url="https://calendar.google.com/calendar/u/0/r")
    message = Snapshot.objects.create(crawl=crawl, url="https://www.w3.org/mid/example.eml")
    ArchiveResult.objects.create(snapshot=message, plugin="email", status="succeeded")
    for url in (
        "https://www.theglobeandmail.com/canada/",
        "https://www.dailymail.co.uk/",
        "https://stackoverflow.com/questions/31036746/add-calendar-event-using-python-caldav",
        "https://www.moma.org/calendar/exhibitions/5439",
        "https://agent.email/skill.md",
    ):
        other = Snapshot.objects.create(crawl=crawl, url=url)
        ArchiveResult.objects.create(snapshot=other, plugin="calendar", status="failed")
        ArchiveResult.objects.create(snapshot=other, plugin="email_extractor", status="succeeded")
    assert set(Folder.select_snapshots(Snapshot.objects.all(), folder.pk)) == {gmail, webmail, calendar, message}


@pytest.mark.django_db
def test_smart_folder_ownership(admin_client, admin_user):
    from archivebox.plugins.discovery import get_plugin_icon

    def owner(folder=None):
        params = {"folder_id": folder.pk} if folder else {}
        response = admin_client.get(reverse("admin:core_folder_rules"), params, HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 200
        return response.json()["owner_html"]

    media = Folder.objects.get(name="🗂️ Media Types")
    for name, plugin in (
        ("🎥 Videos", "vidgrid"),
        ("🎵 Music", "musiclist"),
        ("🎙️ Podcasts", "podcastlist"),
        ("📄 PDFs", "pdfgrid"),
        ("📖 Articles", "articlegrid"),
        ("💬 Discussions", "discussions"),
        ("📰 News", "readability"),
        ("✉️ Email & Calendar", "email"),
        ("👾 Developer", "git"),
    ):
        folder = media.children.get(name=name)
        assert folder.is_default and folder.plugin == plugin
        html = owner(folder)
        assert "Provided by plugin:" in html
        assert f'href="https://plugins.archivebox.io/#{plugin}"' in html
        assert get_plugin_icon(plugin) in html
    for name in ("📥 Inbox", "⭐️ Favorites", "🗂️ Media Types", ">1GB", str(timezone.now().year)):
        folder = Folder.objects.get(name=name)
        assert folder.is_default and folder.plugin is None
        assert "Defaults" in owner(folder)
    videos = media.children.get(name="🎥 Videos")
    videos.rules = {"viewer": "articlegrid"}
    videos.save()
    assert videos.plugin == "vidgrid"
    videos.delete()
    replacement = Folder.objects.create(parent=media, name="🎥 Videos", created_by=admin_user, rules={"viewer": "vidgrid"})
    assert replacement.plugin is None and not replacement.is_default
    assert owner(replacement) == owner() == ""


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
def test_discussions_folder(admin_client, crawl):
    from archivebox.plugins.discovery import get_snapshot_list_views

    folder = Folder.objects.get(name="💬 Discussions")
    assert folder.rules is not None
    assert folder.rules["viewer"] == "discussions"
    snapshot = Snapshot.objects.create(
        crawl=crawl,
        url="https://arstechnica.com/civis/threads/watch-militarized-microbes-use-some-sophisticated-weapons-to-snare-prey.1380035/",
    )
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="forumdl",
        status="succeeded",
        output_files={"DiscussionForumPosting.jsonld": {"size": 3400}},
    )
    Snapshot.objects.create(crawl=crawl, url="https://arstechnica.com/")
    page = admin_client.get(reverse("admin:core_snapshot_changelist"), {"folder": folder.pk}, HTTP_HOST=ADMIN_TEST_HOST)
    assert page.status_code == 200
    installed = "discussions" in get_snapshot_list_views()
    assert folder.rules is not None
    assert ("query" in folder.rules) == (not installed)
    assert page.context["cl"].snapshot_view == ("discussions" if installed else "list")
    assert page.context["cl"].query == ""
    assert page.context["cl"].result_list == [snapshot]


@pytest.mark.django_db(transaction=True)
def test_defaults_upgrade_populated_collection(initialized_archive):
    from django.db import connection
    from django.db.migrations.executor import MigrationExecutor

    from archivebox.api.models import Rule
    from archivebox.personas.models import Persona
    from archivebox.tests.test_orm_helpers import use_archivebox_db

    # The write guard only permits the migration owner to write historical schemas.
    with use_archivebox_db(initialized_archive), migration_lock():
        # Exercise the actual upgrade path with data present before the first
        # fixture migration, including a folder that owns an existing snapshot.
        expected_rules = set(Rule.objects.values_list("name", "enabled"))
        expected_media = list(Folder.objects.filter(parent__name="🗂️ Media Types").values_list("name", "rules"))
        # The collection predates folder permissions and snapshot ownership.
        targets = [("core", "0068_repair_snapshot_tag_id"), ("personas", "0004_hydrate_persona_permissions")]
        executor = MigrationExecutor(connection)
        executor.migrate(targets)
        apps = executor.loader.project_state(targets).apps
        OldFolder = apps.get_model("core", "Folder")
        OldFolder.objects.all().delete()
        # Deletion reads the entire Persona, including fields that did not exist at 0004.
        apps.get_model("personas", "Persona").objects.filter(name="Anonymous").delete()
        assert not Rule.objects.exists()
        saved = OldFolder.objects.create(name="Sizes", position=8)
        crawl = apps.get_model("crawls", "Crawl").objects.create(urls="https://news.ycombinator.com/")
        snapshot = apps.get_model("core", "Snapshot").objects.create(url=crawl.urls, crawl=crawl, folder=saved, timestamp="1735690000")
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())

        assert Snapshot.objects.get(pk=snapshot.pk).folder_id == saved.pk
        assert Folder.objects.get(pk=saved.pk).position == 8
        assert list(Folder.objects.filter(parent__name="🗂️ Media Types").values_list("name", "rules")) == expected_media
        assert not saved.children.exists()
        assert Folder.objects.filter(parent__name="Sizes (smart)").count() == 5
        assert Folder.objects.filter(parent__name="Years").count() == 5
        assert require(Folder.objects.get(name="⭐️ Favorites").rules)["value"] == "⭐"
        assert set(Rule.objects.values_list("name", "enabled")) == expected_rules
        assert Tag.objects.get(name="depth=1")
        anonymous = Persona.objects.get(name="Anonymous")
        assert anonymous.burned_at is None
        assert require(anonymous.config)["URL_DENYLIST"].startswith("preset:login\n")


@pytest.mark.django_db(transaction=True)
def test_upgrade_after_original_smart_folder_migration(initialized_archive):
    from django.db import connection
    from django.db.migrations.executor import MigrationExecutor

    from archivebox.tests.test_orm_helpers import use_archivebox_db

    # The write guard only permits the migration owner to write historical schemas.
    with use_archivebox_db(initialized_archive), migration_lock():
        # Compare the same historical fields on both sides of the upgrade.
        state = MigrationExecutor(connection).migrate([("core", "0069_default_smart_folders")])
        Folder = state.apps.get_model("core", "Folder")
        media = Folder.objects.get(name="🗂️ Media Types")
        media.rules["limit"] = 50
        media.save()
        # Simulate a collection that first ran 0069 in an earlier year.
        years = Folder.objects.get(name="Years")
        for i, child in enumerate(years.children.all()):
            child.name = str(timezone.now().year - 10 - i)
            child.rules = {"query": f"bookmarked:{child.name}"}
            child.save()
        sizes = Folder.objects.get(name="Sizes")
        sizes.children.all().delete()
        sizes.rules["query"] = "domain:*.bandcamp.com"
        sizes.save()
        media.children.exclude(name__in=["🎵 Music", "✉️ Email & Calendar"]).delete()
        email = media.children.get(name="✉️ Email & Calendar")
        new_rule = email.rules
        email.rules = {"query": "domain:mail OR plugins:email OR plugins:calendar OR url:calendar"}
        email.save()
        music = media.children.get(name="🎵 Music")
        music.rules = {"query": "domain:*.bandcamp.com"}
        music.position = 42
        music.save()
        before = list(Folder.objects.exclude(pk=email.pk).values())
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
        assert media.children.get(name="💬 Discussions").rules["viewer"] == "discussions"
        assert media.children.count() == 9
        assert years.children.count() == 5
        assert not sizes.children.exists()
        assert Folder.objects.filter(parent__name="Sizes (smart)").count() == 5
        email.refresh_from_db()
        assert email.rules == new_rule
        assert not Folder.objects.filter(name="🗂️ Media Types (smart)").exists()
        assert list(Folder.objects.filter(pk__in=[row["id"] for row in before]).values()) == before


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
