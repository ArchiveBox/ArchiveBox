from django_model_workers.memory_observer import MemoryObserver as BaseMemoryObserver
from archivebox.workers.request_activity import request_stats


class MemoryObserver(BaseMemoryObserver):
    activity = request_stats
    groups = (
        ("archivebox.misc.serve_static", "replay"),
        ("archivebox.search.", "search"),
        ("archivebox.core.exports", "export"),
        ("archivebox.core.templatetags.", "render"),
        ("django.template.", "render"),
        ("django.db.", "database"),
        ("archivebox.core.views", "view"),
        ("abx_plugins.plugins.", "plugin"),
    )

    families = (
        ("archivebox.core.views", {"_serve_original_domain_replay", "_visible_replay_snapshots_for_domain"}, "original_replay"),
        ("archivebox.core.views", {"_serve_snapshot_replay"}, "snapshot_replay"),
        ("archivebox.misc.serve_static", {"serve_static_with_byterange_support"}, "static"),
        ("archivebox.core.admin_snapshots", {"changelist_view", "get_queryset", "get_results"}, "admin"),
        (
            "archivebox.search.views",
            {"snapshot_search_stream_view", "run_search", "iter_search_result_ids", "iter_meta_search_ids", "iter_url_prefix_search_ids"},
            "search",
        ),
        (
            "abx_plugins.plugins.opencode.views",
            {"_dispatch", "agent_view", "opencode_proxy_view", "agent_browser_view", "websocket_view", "_websocket_context"},
            "opencode",
        ),
    )
