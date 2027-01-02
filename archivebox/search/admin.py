__package__ = "archivebox.search"

from typing import Any

from django.contrib import admin
from django.contrib.admin.views.main import ChangeList

from archivebox.search.config import (
    get_search_mode,
    get_search_mode_backend,
    get_search_mode_base,
    get_search_mode_options,
)
from archivebox.search.query import IncompleteSearch, query_search_index, url_search_q
from django_abx_search.backends import filter_search_ids, normalize_uuid, ranked_page_ids
from django_abx_search.change_list.search import SearchAdminMixin
from archivebox.search.views import get_cached_search_state, snapshot_search_queryset


def cached_search_rank_page(request, *, start, size):
    """Read cached rank in bounded batches, rechecking the current filter scope."""
    scope = getattr(request, "_archivebox_search_rank_scope", None)
    if scope is None or "o" in request.GET:
        return None
    return ranked_page_ids(scope, request._archivebox_search_ranks, start=start, size=size, normalize=normalize_uuid)


class SearchResultsChangeList(ChangeList):
    """Django admin ChangeList with ArchiveBox search mode state."""

    def __init__(self, request, *args, **kwargs):
        """Capture normalized search mode before Django builds results."""
        self.search_mode = get_search_mode(request.GET.get("search_mode") or "query", config=request.archivebox_config)
        self.search_mode_backend = get_search_mode_backend(self.search_mode, config=request.archivebox_config)
        super().__init__(request, *args, **kwargs)
        self.embedded_changelist = request.GET.get("_embedded") == "crawl"
        self.search_stream_complete = bool(getattr(request, "_archivebox_search_complete", False))

    def get_results(self, request):
        """Populate normal admin results plus search-index hint state."""
        super().get_results(request)
        self.show_search_index_hint = bool(
            self.opts.model_name == "snapshot"
            and self.query
            and self.result_count == 0
            and get_search_mode_base(self.search_mode, config=getattr(request, "archivebox_config")) == "contents"
            and self.search_mode_backend,
        )

    def get_filters_params(self, params=None):
        """Remove UI-only search params before admin filter processing."""
        lookup_params = super().get_filters_params(params)
        lookup_params.pop("external", None)
        lookup_params.pop("search_mode", None)
        lookup_params.pop("_embedded", None)
        lookup_params.pop("per_page", None)
        lookup_params.pop("_archivebox_select_all", None)
        return lookup_params


class ModelSearchAdminMixin(SearchAdminMixin):
    def get_search_backend(self, request):
        from archivebox.plugins.discovery import get_plugin_app
        from archivebox.search.backends import get_backend

        provider = get_backend(config=request.archivebox_config)
        return get_plugin_app(provider.name) if provider else None


class SearchResultsAdminMixin(admin.ModelAdmin):
    """Mixin that routes admin searches through ArchiveBox search modes."""

    show_search_mode_selector = True

    def get_changelist(self, request, **kwargs):
        """Return the ArchiveBox search-aware ChangeList class."""
        return SearchResultsChangeList

    def get_default_search_mode(self):
        """Return the default search mode for the current request config."""
        return "query"

    def get_search_mode_options(self):
        """Return selector options for the current request config."""
        return get_search_mode_options(config=getattr(self, "request").archivebox_config)

    def get_search_results(self, request, queryset, search_term: str):
        """Apply admin search semantics to a changelist queryset."""

        if request.GET.get("external") and queryset.model._meta.label_lower == "core.snapshot":
            # Remote hits are display-only and cannot be selected for local actions.
            return queryset.none(), False
        search_term = search_term.strip()
        if not search_term:
            return super().get_search_results(request, queryset, search_term)
        search_mode = get_search_mode(request.GET.get("search_mode") or "query", config=getattr(request, "archivebox_config"))
        if get_search_mode_base(search_mode, config=getattr(request, "archivebox_config")) == "url":
            setattr(request, "_archivebox_search_complete", True)
            return queryset.filter(url_search_q(search_term)), False
        if queryset.model._meta.label_lower == "core.snapshot" and request.GET.get("_embedded") != "crawl":
            action = request.method == "POST" and "action" in request.POST
            # Django builds the changelist and then asks for its queryset again
            # for the action. Pin one membership for both calls on this request.
            state: dict[str, Any] | None = getattr(request, "_archivebox_action_search", None)
            if state is None:
                state = get_cached_search_state(request, public=False)
            # SQL streams cache only a preview. An action can evaluate the full
            # predicate immediately, including when another node served the GET.
            settled = action or bool(state and state.get("done"))
            filtered = snapshot_search_queryset(
                queryset,
                search_term,
                search_mode=search_mode,
                ranked="o" not in request.GET,
                settled=settled,
                public=False,
            )
            if filtered is not None:
                setattr(request, "_archivebox_search_complete", True)
                if settled:
                    # The producer only supplied a preview. Membership, order
                    # and actions use the live predicate across the full scope.
                    setattr(request, "_archivebox_search_sql", True)
                    setattr(request, "_archivebox_search_rank_scope", queryset)
                return filtered, False
            if action:
                if not state or not state.get("done") or state.get("partial"):
                    from archivebox.search.views import iter_search_result_ids

                    # Consume the same providers as the streamed GET, including
                    # its scan limits. Never submit a partial set to the action.
                    try:
                        ids = list(
                            iter_search_result_ids(
                                search_term,
                                queryset.order_by(),
                                search_mode=search_mode,
                                config=getattr(request, "archivebox_config"),
                                allow_search_fallback=getattr(request.user, "is_staff", False),
                            ),
                        )
                    except IncompleteSearch:
                        raise
                    except Exception as exc:
                        raise IncompleteSearch from exc
                    state = {"ids": ids, "done": True}
                setattr(request, "_archivebox_action_search", state)
            setattr(request, "_archivebox_search_complete", settled)
            if state is not None:
                cached_ids = state.get("ids") or []
                if not cached_ids:
                    return queryset.none(), False
                setattr(request, "_archivebox_search_ranks", {snapshot_id: index for index, snapshot_id in enumerate(cached_ids)})
                setattr(request, "_archivebox_search_rank_scope", queryset)
                ranked = filter_search_ids(queryset, cached_ids, ranked=True)
                return (ranked if "o" in request.GET else ranked.order_by("search_rank")), False
            return queryset.none(), False

        if get_search_mode_base(search_mode, config=getattr(request, "archivebox_config")) == "meta":
            qs, use_distinct = super().get_search_results(request, queryset, search_term)
            return qs, use_distinct
        if request.GET.get("_embedded") == "crawl":
            if search_mode == "query":
                from archivebox.search.query import apply_snapshot_search

                return apply_snapshot_search(queryset, search_term, config=getattr(request, "archivebox_config")), False
            try:
                return queryset.filter(
                    pk__in=query_search_index(
                        search_term,
                        search_mode=search_mode,
                        config=getattr(request, "archivebox_config"),
                        scope=queryset,
                    ).values("pk"),
                ), False
            except Exception as err:
                print(f"[!] Error while using search backend: {err.__class__.__name__} {err}")
                return queryset.none(), False
        return queryset.none(), False
