"""Install editable smart folders once for new and existing collections."""

from django.db import migrations
from django.utils import timezone

# Keep the initial searches editable like any other saved search. A wildcard
# includes the apex and its subdomains, without matching lookalike hostnames.
NEWS = """
apnews.com reuters.com afp.com bbc.com bbc.co.uk cnn.com npr.org pbs.org cbsnews.com nbcnews.com
abcnews.go.com foxnews.com cnbc.com washingtonpost.com nytimes.com wsj.com bloomberg.com ft.com economist.com theguardian.com
theatlantic.com theintercept.com time.com politico.com axios.com vox.com slate.com propublica.org forbes.com fortune.com
usatoday.com latimes.com bostonglobe.com sfchronicle.com chicagotribune.com seattletimes.com miamiherald.com denverpost.com nypost.com thehill.com
aljazeera.com dw.com france24.com euronews.com independent.co.uk telegraph.co.uk sky.com irishtimes.com spiegel.de lemonde.fr
lefigaro.fr elpais.com corriere.it repubblica.it faz.net sueddeutsche.de nzz.ch svt.se nrk.no yle.fi
cbc.ca ctvnews.ca theglobeandmail.com thestar.com abc.net.au smh.com.au theage.com.au rnz.co.nz nzherald.co.nz scmp.com
japantimes.co.jp nhk.or.jp nikkei.com straitstimes.com channelnewsasia.com thehindu.com indianexpress.com ndtv.com hindustantimes.com dawn.com
news24.com dailymaverick.co.za nation.africa globo.com folha.uol.com.br clarin.com lanacion.com.ar eluniversal.com.mx buenosairesherald.com riotimesonline.com
arstechnica.com theverge.com wired.com techcrunch.com theregister.com engadget.com scientificamerican.com nature.com science.org newscientist.com
"""
SOCIAL = """
x.com twitter.com facebook.com fb.com instagram.com threads.net threads.com whatsapp.com wa.me t.me
telegram.org reddit.com redd.it news.ycombinator.com youtube.com youtu.be tiktok.com linkedin.com bsky.app mastodon.social
tumblr.com pinterest.com snapchat.com discord.com discord.gg twitch.tv quora.com stackoverflow.com stackexchange.com lemmy.world
lobste.rs slashdot.org metafilter.com digg.com meetup.com nextdoor.com medium.com substack.com flickr.com imgur.com
weibo.com wechat.com qq.com vk.com douyin.com bilibili.com zhihu.com line.me kakaotalk.com dev.to
telegram.me telegram.dog pin.it bsky.social vimeo.com discourse.org
"""


def domains(hosts):
    return "domain:" + ",".join(f"*.{host}" for host in hosts.split())


# Bare "mail" and "calendar" also match newspapers and event listings.
# Scope other hosts to successful captures by the specific plugin.
EMAIL_AND_CALENDAR = {
    "query": (
        "domain__istartswith:mail. OR domain__istartswith:calendar. "
        "OR archiveresult__email__status__exact:succeeded OR archiveresult__calendar__status__exact:succeeded"
    ),
}


def create_default_folders(apps, schema_editor):
    from archivebox.plugins.discovery import get_plugin_apps

    alias = schema_editor.connection.alias
    Folder = apps.get_model("core", "Folder")
    folders = Folder.objects.using(alias)
    # All collections get the fixtures on upgrade, regardless of their contents.
    # Match by path and set defaults only on insert. Neither startup nor login
    # should undo an owner's later edits, reordering or deletions.
    folders.get_or_create(
        parent=None,
        name="⭐️ Favorites",
        defaults={"position": 1, "rules": {"field": "tags__name", "lookup": "icontains", "value": "⭐"}},
    )

    def viewer_rules(viewer, fallback):
        from archivebox.plugins.discovery import get_snapshot_list_views

        # An older plugin bundle may lack a viewer. Keep the folder searchable
        # there, without pinning a second filter when the viewer is installed.
        return {"viewer": viewer} if viewer in get_snapshot_list_views() else {"viewer": viewer, "query": fallback}

    def group(name, position, children):
        container = {"field": "folder", "lookup": "in_children", "value": "self"}
        # A manual folder can own captures. Giving it children would change
        # its meaning, so follow the Inbox migration's naming convention.
        for label in (name, f"{name} (smart)"):
            parent, _ = folders.get_or_create(parent=None, name=label, defaults={"position": position, "rules": container})
            # Mirror Folder.is_container on the historical model. An extra
            # query changes membership, so never add children to that rule.
            if parent.rules and {k: v for k, v in parent.rules.items() if k not in {"limit", "sort", "viewer"}} == container:
                break
        else:
            return
        # Years is one dated set, not a rolling calendar. If 0069 seeded it
        # last year, 0070 must not append a sixth year or undo later edits.
        if name == "Years" and folders.filter(parent=parent).exists():
            return
        existing = set(folders.filter(parent=parent, name__in=[label for label, _ in children]).values_list("name", flat=True))
        folders.bulk_create(
            [
                Folder(parent=parent, position=i, name=label, rules=rules)
                for i, (label, rules) in enumerate(children)
                if label not in existing
            ],
        )

    # Read the original plugin fixtures here, before 0070 checks for missing
    # children. Re-seeding them in a later migration would undo deletions.
    viewers = [
        # The viewer supplies its own filetype filter. Saving a second
        # query here would keep filtering by the old type after a switch.
        ("🎥 Videos", {"viewer": "vidgrid"}),
        ("🎵 Music", {"viewer": "musiclist"}),
        ("🎙️ Podcasts", {"viewer": "podcastlist"}),
        ("📄 PDFs", {"viewer": "pdfgrid"}),
        ("📖 Articles", {"viewer": "articlegrid"}),
        (
            "💬 Social Media",
            viewer_rules(
                "sociallist",
                domains(SOCIAL) + " OR plugins:forumdl OR plugins:telegram OR plugins:whatsapp OR plugins:pinterest OR plugins:gallerydl",
            ),
        ),
    ]

    # Earlier bundles and collections with an unavailable viewer still
    # need the fallback search. Never let a separate plugin occupy its slot.
    apps = get_plugin_apps()
    for i, (_, rules) in enumerate(viewers):
        if row := getattr(apps.get(rules["viewer"]), "MEDIA_FOLDER", None):
            viewers[i] = (row["name"], row["rules"])

    group(
        "🗂️ Media Types",
        2,
        [
            ("📰 News", {"query": f"domain:news,journal,times OR plugins:readability OR {domains(NEWS)}"}),
            *viewers,
            ("✉️ Email & Calendar", EMAIL_AND_CALENDAR),
            (
                "👾 Developer",
                {
                    "query": "plugins:git OR plugins:packageregistry OR domain:*.github.com,*.gitlab.com,*.bitbucket.org,*.pypi.org,*.npmjs.com",
                },
            ),
        ],
    )

    def size(lookup, amount, unit="MB"):
        return {"field": "output_size", "lookup": lookup, "value": {"amount": amount, "unit": unit}}

    # These are overlapping thresholds. Only the 250 MB view stops at 1 GB.
    group(
        "Sizes",
        3,
        [
            (">1GB", size("gte", "1", "GB")),
            (">250mb", {"op": "AND", "sort": "output_size", "rules": [size("gte", "250"), size("lt", "1", "GB")]}),
            (">50mb", size("gte", "50")),
            (">20mb", size("gte", "20")),
            ("<1mb", size("lt", "1")),
        ],
    )
    year = timezone.now().year
    group("Years", 4, [(str(y), {"query": f"bookmarked:{y}"}) for y in range(year, year - 5, -1)])

    if schema_editor.connection.vendor == "sqlite":
        # Only Folder rows can acquire new foreign keys. A collection-wide
        # check would scan every capture and result while holding the writer.
        schema_editor.connection.check_constraints(table_names=[Folder._meta.db_table])
        schema_editor.checked_foreign_keys = True


class Migration(migrations.Migration):
    dependencies = [("core", "0068_repair_snapshot_tag_id")]
    # Removing the defaults on reversal could destroy a user's edited folders.
    operations = [migrations.RunPython(create_default_folders, migrations.RunPython.noop)]
