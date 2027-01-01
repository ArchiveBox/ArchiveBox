from collections.abc import Callable
from functools import partial
from html import unescape
from shutil import copyfileobj
from tempfile import TemporaryFile

from archivebox.config.common import get_request_config
from archivebox.core.routes_util import (
    build_snapshot_detail_path,
    build_web_url,
    get_admin_base_url,
    get_api_base_url,
)
from django.http import HttpRequest, HttpResponse
from django.utils.feedgenerator import Rss201rev2Feed
from django.utils.xmlutils import SimplerXMLGenerator


class _SpooledSnapshotRssFeed(Rss201rev2Feed):
    """Keep one Django-generated item in memory while tracking the channel date."""

    def __init__(self, output, items, **kwargs):
        super().__init__(**kwargs)
        self.output = output
        self.item_file = items
        self.item_xml = SimplerXMLGenerator(items, "utf-8", short_empty_elements=True)
        self.latest_date = None

    def add_item(self, *args, **kwargs):
        super().add_item(*args, **kwargs)
        for key in ("updateddate", "pubdate"):
            date = self.items[0].get(key)
            if date and (self.latest_date is None or date > self.latest_date):
                self.latest_date = date
        super().write_items(self.item_xml)
        self.items.clear()

    def latest_post_date(self):
        return self.latest_date or super().latest_post_date()

    def write_items(self, handler):
        # The root elements have been written to the same UTF-8 text output;
        # these are already escaped Django item fragments, not raw input.
        self.item_file.seek(0)
        copyfileobj(self.item_file, self.output, length=64 * 1024)


def _snapshots_rss_feed(request, *, snapshots, title, feed_factory: Callable[..., Rss201rev2Feed] = Rss201rev2Feed):
    config = get_request_config(request)
    # A feed can outlive the LAN or tailnet used to download it. Keep both
    # its self link and every archived item on the canonical server.
    web_base_url = build_web_url("/", request=None if config.BASE_URL else request, config=config).rstrip("/")
    from archivebox.exports.queryset import CREDENTIAL_PARAMETERS

    feed_query = request.GET.copy()
    for key in list(feed_query):
        if key.lower() in CREDENTIAL_PARAMETERS:
            feed_query.pop(key)
    feed_path = request.path
    feed_url = request.build_absolute_uri(f"{feed_path}?{feed_query.urlencode()}" if feed_query else feed_path)
    if "," in config.BASE_URL:
        base_url = get_admin_base_url(config=config) if feed_path.startswith("/admin/") else get_api_base_url(config=config)
        feed_url = base_url + feed_path + (f"?{feed_query.urlencode()}" if feed_query else "")

    feed = feed_factory(
        title=title,
        link=f"{web_base_url}/public/",
        description="Recently added ArchiveBox snapshots.",
        language="en",
        feed_url=feed_url,
    )

    for snapshot in snapshots:
        # Every item shares this request's web origin. Rebuilding it for each
        # snapshot repeats config/host parsing throughout large RSS exports.
        archived_url = web_base_url + build_snapshot_detail_path(snapshot.archive_path_from_db)
        rss_tags = getattr(snapshot, "_rss_export_tags", None)
        tags = [tag.name for tag in (snapshot.tags.all() if rss_tags is None else rss_tags)]
        crawl_user = snapshot.crawl.created_by if snapshot.crawl_id else None
        description = f"Original URL: {snapshot.url}\nArchived snapshot: {archived_url}"
        feed.add_item(
            title=unescape(snapshot.title or snapshot.url),
            link=archived_url or web_base_url,
            description=description,
            unique_id=str(snapshot.id),
            unique_id_is_permalink=False,
            pubdate=snapshot.bookmarked_at or snapshot.created_at,
            updateddate=snapshot.modified_at,
            author_name=crawl_user.username if crawl_user else None,
            categories=tags,
        )

    return feed


def _snapshots_rss_response(request: HttpRequest, *, snapshots, title: str = "ArchiveBox Snapshots") -> HttpResponse:
    feed = _snapshots_rss_feed(request, snapshots=snapshots, title=title)
    return HttpResponse(feed.writeString("utf-8"), content_type="application/rss+xml; charset=utf-8")


def _write_spooled_snapshots_rss(request, *, snapshots, output):
    with TemporaryFile(mode="w+", encoding="utf-8", newline="") as items:
        feed = _snapshots_rss_feed(
            request,
            snapshots=snapshots,
            title="ArchiveBox Snapshots",
            feed_factory=partial(_SpooledSnapshotRssFeed, output, items),
        )
        feed.write(output, "utf-8")
