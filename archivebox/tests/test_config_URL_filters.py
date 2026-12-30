"""Tests for URL_ALLOWLIST and URL_DENYLIST behavior."""

import pytest

from archivebox.config.common import ArchivingConfig
from archivebox.crawls.models import Crawl

pytestmark = pytest.mark.django_db


def test_url_presets_match_hosts_and_routes_with_deny_precedence(admin_user):
    urls = [
        "https://de.wikipedia.org/wiki/Internet_Archive",
        "https://github.com/ArchiveBox/ArchiveBox",
        "https://github.com/login",
        "https://github.com.evil.org/?next=https://github.com/",
        "https://x.com/ArchiveBoxApp/status/123456",
        "https://x.com/messages/123456",
        "https://mail.google.co.uk/mail/u/0/",
    ]
    crawl = Crawl.objects.create(
        urls="\n".join(urls),
        created_by=admin_user,
        config={
            "DEFAULT_URL_DENYLIST": "",
            "URL_ALLOWLIST": "preset:wikipedia\npreset:github\npreset:social\nmail.google.co.uk",
            "URL_DENYLIST": "preset:login\npreset:gmail",
        },
    )
    assert {snapshot.url for snapshot in crawl.create_snapshots_from_urls()} == {urls[0], urls[1], urls[4]}
    assert crawl.url_passes_compiled_filters(urls[5], allowlist=["preset:messages"], denylist=[])
    assert not crawl.url_passes_compiled_filters(urls[5], allowlist=["preset:social"], denylist=[])


def test_discovered_asset_rules_can_be_edited_without_blocking_seeds():
    url = "https://archivebox.io/app.js"
    crawl = Crawl()
    assert not crawl.url_passes_filters(url, depth=1, use_effective_config=False)
    crawl.config = {"DISCOVERED_URL_DENYLIST": r"(?i)\.css$"}
    assert crawl.url_passes_filters(url, depth=1, use_effective_config=False)
    assert not crawl.url_passes_filters("https://archivebox.io/app.CSS", depth=1, use_effective_config=False)
    assert crawl.url_passes_filters("https://archivebox.io/app.CSS", depth=0, use_effective_config=False)


def test_page_assets_are_only_snapshotted_when_submitted_directly(admin_user):
    root = "https://www.thebeliever.net/the-other-epidemic/"
    crawl = Crawl.objects.create(urls=root, max_depth=1, created_by=admin_user)
    parent = crawl.create_snapshots_from_urls()[0]
    assets = [
        "https://cdn.viafoura.net/chunks/205.c859ee3ebfa1b7297d57.css?v=1",
        "https://use.typekit.net/font.woff2",
        root + "app.mjs#module",
        root + "photo.webp?width=640",
        root + "icon.svg#mark",
    ]
    article = root + "?cover=photo.jpg"
    records = [{"url": url} for url in [*assets, article]]
    records.extend(
        [
            {"url": root + "cover?w=640"},
            {"url": root + "cover?w=640", "resourceType": "image"},
            {"url": root + "bundle", "resourceType": "script"},
            {"url": root + "bundle"},
        ],
    )
    created = crawl.create_discovered_snapshots(parent, records, depth=1)
    assert [snapshot.url for snapshot in created] == [article]
    seeds = crawl.create_discovered_snapshots(None, [{"url": url} for url in assets], depth=0)
    assert {snapshot.url for snapshot in seeds} == set(assets)


def test_recursive_discovery_skips_actions_and_embedded_resources(admin_user):
    crawl = Crawl.objects.create(urls="https://news.ycombinator.com/", max_depth=1, created_by=admin_user)
    parent = crawl.create_snapshots_from_urls()[0]
    blocked = [
        "https://news.ycombinator.com/reply?id=123&goto=item",
        "https://news.ycombinator.com/fave?id=123",  # codespell:ignore fave
        "https://old.reddit.com/api/vote",
        "https://www.reddit.com/r/django/submit/?url=https://archivebox.io",
        "https://www.reddit.com/message/compose/?to=django",
        "https://twitter.com/intent/retweet?tweet_id=123",
        "https://x.com/intent/like?tweet_id=123",
        "https://x.com/compose/post?in_reply_to=123",
        "https://x.com/archivebox/status/123/analytics",
        "https://mobile.twitter.com/i/web/status/123/analytics/?s=20",
        "https://x.com/i/jf/onboarding/web?mode=login&redirect_after_login=/archivebox",
        "https://x.com/messages/compose?recipient_id=123",
        "https://platform.twitter.com/widgets/tweet_button.1227a5674072e080ffb1ba14ac0c1079.en.html",
        "https://accounts.google.com/gsi/button?type=standard",
        "https://accounts.google.com/ServiceLogin?continue=https://archivebox.io",
        "https://widgets.wp.com/likes/master.html",
        "https://ma.tt/2024/01/blogging/?share=facebook&nb=1",
        "https://ma.tt/2024/01/blogging/?like_comment=123&_wpnonce=abcdef",
        "https://stackoverflow.com/posts/11227809/edit",
        "https://apple.stackexchange.com/posts/123/edit",
        "https://de-de.facebook.com/sharer/sharer.php?u=https://archivebox.io",
        "https://www.facebook.com/v2.6/plugins/share_button.php?href=https://archivebox.io",
        "https://www.linkedin.com/messaging/compose/?profileUrn=123",
        "https://bsky.app/intent/compose?text=ArchiveBox",
        "https://www.facebook.com/sharer/sharer.php?u=https://archivebox.io",
        "https://www.linkedin.com/sharing/share-offsite/?url=https://archivebox.io",
        "https://draft.blogger.com/comment/delete/123/456",
        "https://github.com/login?return_to=ArchiveBox",
        "https://arxiv.org/IgnoreMe",
        "https://wordpress.org/wp-login.php?redirect_to=/",
        "https://en.m.wikipedia.org/w/index.php?title=Archive&action=edit&section=3",
        "https://archivebox.io/blog/?replytocom=42",
        "https://avatars.githubusercontent.com/u/123?v=4",
        "https://secure.gravatar.com/avatar/abc123?s=48",
        "https://www.googletagmanager.com/gtag/js?id=123",
        "http://www.w3.org/2000/svg%27%20viewBox=%270",
        "http://www.w3.org/1999/xhtml",
        "https://ogp.me/ns/article#",
    ]
    allowed = [
        "https://news.ycombinator.com/item?id=123",
        "https://news.ycombinator.com/reply-guide",
        "https://www.reddit.com/r/django/comments/abc123/submit/",
        "https://x.com/archivebox/status/123",
        "https://x.com/analytics",
        "https://x.com/intent/user?screen_name=archivebox",
        "https://x.com/archivebox/status/123/quotes",
        "https://x.com/archivebox/status/123/history",
        "https://x.com/archivebox/status/123/photo/1",
        "https://news.ycombinator.com/item?id=21324768#21324835",
        "https://news.ycombinator.com/user?id=pg",
        "https://www.reddit.com/user/spez/",
        "https://www.reddit.com/r/explainlikeimfive/comments/atcf5o/eli5_how_can_the_color_spectrum_be_wrapped_into_a/eh0l4sh/",
        "https://stackoverflow.com/questions/11227809/",
        "https://stackoverflow.com/posts/11227809/revisions",
        "https://github.com/ArchiveBox/ArchiveBox/discussions/1933",
        "https://www.linkedin.com/in/nicksweeting/",
        "https://ma.tt/2024/01/blogging/#comment-123",
        "https://archivebox.io/blog/?share=abc123",
        "https://archivebox.io/blog/?next=https://x.com/archivebox/status/123/analytics",
        "https://x.com.example.org/intent/like?tweet_id=123",
        "https://www.facebook.com/share/p/123/",
        "https://github.com/ArchiveBox/ArchiveBox/actions/runs/123",
        "https://github.com/ArchiveBox/ArchiveBox/blob/dev/login",
        "https://arxiv.org/abs/2402.06184",
        "https://arxiv.org/IgnoreMeToo",
        "https://archivebox.io/IgnoreMe",
        "https://github.com/WordPress/WordPress/blob/master/wp-login.php",
        "https://en.wikipedia.org/w/index.php?title=Archive&action=history",
        "https://en.wikipedia.org/wiki/Vote",
        "https://archivebox.io/blog/?next=https://x.com/intent/tweet",
        "https://archivebox.io/blog/?next=https://fonts.googleapis.com/css",
        "https://archivebox.io/share/123",
        "https://www.w3.org/TR/SVG2/",
        "https://schema.org/Person",
    ]
    children = crawl.create_discovered_snapshots(parent, [{"url": url} for url in blocked + allowed], depth=1)
    assert {child.url for child in children} == set(allowed)


def test_extensionless_resources_and_telemetry_never_consume_snapshot_slots(admin_user):
    crawl = Crawl.objects.create(urls="https://en.wikipedia.org/wiki/Archiving", created_by=admin_user, max_depth=1)
    parent = crawl.create_snapshots_from_urls()[0]
    excluded = [
        "https://rr1---sn-nvopjoxu-nwjs.googlevideo.com/initplayback?source=youtube",
        "https://s.youtube.com/api/stats/watchtime?cl=1",
        "https://www.youtube.com/ytcs/adinteraction?xi=1",
        "https://sponsored-ads.amazon.com/imp?p=1",
        "https://ad.doubleclick.net/ddm/trackimp/123",  # codespell:ignore doubleclick
        "https://fonts.googleapis.com/css2?family=Inter",
        "https://en.wikipedia.org/w/load.php?lang=en&modules=startup",
        "https://wikimedia.org/api/rest_v1/media/math/render/svg/123abc",
        "https://www.redditstatic.com/js/concat?chunks=main",
        "https://qsbr.cf2.quoracdn.net/-4-ans_frontend-relay-rspack-27-7ddc0bfc62f853cf.webpack",
        "https://archivebox.io/_next/image?url=%2Flogo.png&w=256&q=80",
        "https://archivebox.io/cdn-cgi/l/email-protection#abc123",
        "https://ma.tt/wp-comments-post.php",
        "https://newassets.hcaptcha.com/captcha/v1/123/static/hcaptcha.html",
        "https://ma.tt/wp-json/oembed/1.0/embed?url=https://ma.tt/",
    ]
    pages = [
        "https://www.youtube.com/watch?v=JyvoN1hIqRo",
        "https://www.youtube.com/redirect?q=https://archivebox.io",
        "https://en.wikipedia.org/wiki/ResourceLoader",
        "https://github.com/vercel/next.js/discussions/123",
        "https://ma.tt/wp-content/uploads/2024/paper.pdf",
        "https://archivebox.io/?next=https://fonts.googleapis.com/css2?family=Inter",
    ]
    records = [{"url": url} for url in excluded + pages]
    assert {s.url for s in crawl.create_discovered_snapshots(parent, records, depth=1)} == set(pages)


def test_default_denylist_excludes_hn_actions_from_discovered_snapshots(admin_user):
    crawl = Crawl.objects.create(
        urls="https://news.ycombinator.com/",
        max_depth=1,
        created_by=admin_user,
        config={"URL_DENYLIST": ArchivingConfig.model_fields["URL_DENYLIST"].default},
    )
    parent = crawl.create_snapshots_from_urls()[0]
    blocked = [
        "https://news.ycombinator.com/vote?id=123&how=up&goto=news",
        "https://news.ycombinator.com/vote?id=123&how=down&goto=news",
        "https://news.ycombinator.com/hide?id=123&goto=news",
        "http://news.ycombinator.com/vote",
        "https://news.ycombinator.com/hide/#123",
        "https://example.com/site.css?v=1",
    ]
    allowed = [
        "https://news.ycombinator.com/item?id=123",
        "https://news.ycombinator.com/user?id=example",
        "https://news.ycombinator.com/from?site=example.com",
        "https://news.ycombinator.com/vote-guide",
        "https://news.ycombinator.com/vote/article",
        "https://example.com/vote?id=123",
        "https://news.ycombinator.com.example.org/hide?id=123",
        "https://example.com/article?next=https://news.ycombinator.com/vote?id=123",
    ]

    created = crawl.create_discovered_snapshots(parent, [{"url": url} for url in blocked + allowed], depth=1)

    assert {snapshot.url for snapshot in created} == set(allowed)
    assert set(crawl.snapshot_set.filter(depth=1).values_list("url", flat=True)) == set(allowed)


def test_create_snapshots_from_urls_respects_url_allowlist_and_denylist(admin_user):
    crawl = Crawl.objects.create(
        urls="\n".join(
            [
                "https://example.com/root",
                "https://static.example.com/app.js",
                "https://other.test/page",
            ],
        ),
        created_by=admin_user,
        config={
            "URL_ALLOWLIST": "example.com",
            "URL_DENYLIST": "static.example.com",
        },
    )

    created = crawl.create_snapshots_from_urls()

    assert [snapshot.url for snapshot in created] == ["https://example.com/root"]


def test_url_filter_regex_lists_preserve_commas_and_split_on_newlines_only(admin_user):
    crawl = Crawl.objects.create(
        urls="\n".join(
            [
                "https://example.com/root",
                "https://example.com/path,with,commas",
                "https://other.test/page",
            ],
        ),
        created_by=admin_user,
        config={
            "URL_ALLOWLIST": r"^https://example\.com/(root|path,with,commas)$" + "\n" + r"^https://other\.test/page$",
            "URL_DENYLIST": r"^https://example\.com/path,with,commas$",
        },
    )

    assert crawl.get_url_allowlist(use_effective_config=False) == [
        r"^https://example\.com/(root|path,with,commas)$",
        r"^https://other\.test/page$",
    ]
    assert crawl.get_url_denylist(use_effective_config=False) == [
        r"^https://example\.com/path,with,commas$",
    ]

    created = crawl.create_snapshots_from_urls()

    assert [snapshot.url for snapshot in created] == [
        "https://example.com/root",
        "https://other.test/page",
    ]


def test_worker_url_filters_override_saved_crawl_and_snapshot(admin_user):
    import os

    from archivebox.core.models import Snapshot

    url = "https://www.kernel.org/"
    crawl = Crawl.objects.create(created_by=admin_user, urls=url, config={"URL_ALLOWLIST": "kernel.org", "ONLY_NEW": True})
    snapshot = Snapshot.objects.create(crawl=crawl, url=url, config={"URL_DENYLIST": ""})
    os.environ.update(URL_BLACKLIST="kernel.org", ONLY_NEW="false")
    assert not crawl.url_passes_filters(url, snapshot=snapshot)
    assert not crawl.url_passes_filters(url, snapshot=snapshot, use_effective_config=False)
    assert crawl.get_current_config()["ONLY_NEW"] is False
    assert snapshot.config["URL_DENYLIST"] == ""
    assert crawl.config["ONLY_NEW"] is True
