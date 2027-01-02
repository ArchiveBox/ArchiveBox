__package__ = "archivebox.core"

from django_url_rules.filters import split_filter_patterns
from collections.abc import Generator
from django.contrib.auth.models import User
import json
import operator
import os
import posixpath
import time
from contextlib import closing
from copy import copy, deepcopy
from functools import cached_property, lru_cache, reduce
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote, unquote, urlparse, urlsplit
from uuid import UUID

from admin_data_views.typing import ItemContext, SectionData, TableContext
from admin_data_views.utils import ItemLink, render_with_item_view, render_with_table_view
from django import template
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import HASH_SESSION_KEY, SESSION_KEY, get_user_model
from django.contrib.auth.mixins import UserPassesTestMixin
from django.contrib.sessions.models import Session
from django.contrib.sessions.backends.db import SessionStore
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.handlers.asgi import ASGIRequest
from django.core.paginator import InvalidPage
from django.db import connection
from django.db.models import Case, Q, When, Field
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseForbidden, JsonResponse, QueryDict
from django.shortcuts import redirect, render
from django.utils.decorators import method_decorator
from django.utils.html import format_html, format_html_join
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.http import content_disposition_header
from django.utils.cache import get_conditional_response, patch_cache_control, patch_vary_headers
from django.utils.functional import SimpleLazyObject
from django.utils.safestring import mark_safe
from django.utils import timezone
from django.views import View
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.csrf import csrf_failure as django_csrf_failure
from django.views.generic import FormView
from django.views.generic.list import ListView


from archivebox.config import CONSTANTS, CONSTANTS_CONFIG, VERSION
from archivebox.config.common import (
    AllCapturePluginsDisabledError,
    SENSITIVE_CONFIG_VALUE_REDACTED,
    UI_MANAGED_CONFIG_KEYS,
    _config_source_inputs,
    find_config_default,
    find_config_section,
    find_config_source,
    find_config_type,
    get_all_configs,
    get_config,
    get_request_config,
    host_config_keys,
    redact_sensitive_config,
)
from archivebox.config.configset import RUNTIME_REPORTING_CONFIG_KEYS
from django_admin_timing import timed_admin_view
from archivebox.core.forms import AddLinkForm, SavePageNowForm
from archivebox.core.models import ArchiveResult, Folder, Snapshot, SnapshotTag, SnapshotQuerySet
from archivebox.memento.views import add_memento_headers, timegate_response, timemap_response
from archivebox.core.permissions import (
    PERMISSIONS_PUBLIC,
    PERMISSIONS_UNLISTED,
    can_view_snapshots,
    can_view_snapshot,
    discoverable_snapshots_queryset,
    public_snapshots_queryset,
    can_read_private_snapshot,
    can_add_crawl,
)
from archivebox.exports.urls import build_snapshot_export_urls
from archivebox.core.routes_util import (
    build_admin_url,
    build_original_url,
    build_snapshot_detail_url,
    build_snapshot_files_url,
    build_snapshot_url,
    build_web_url,
    get_admin_host,
    get_snapshot_host,
    get_snapshot_lookup_key,
    get_web_host,
    host_matches,
    is_snapshot_subdomain,
)
from archivebox.core.snapshot_timing import mark_snapshot_phase, measure_snapshot_io, measure_snapshot_phase
from archivebox.crawls.models import Crawl
from django_abx_search.pagination.paginators import AcceleratedPaginator, hydrate_page, queryset_page, queryset_page_count
from archivebox.misc.serve_static import (
    FAVICON_CACHE_CONTROL,
    _resolve_archive_path,
    _resolve_contained_path,
    _resolve_existing_path,
    _validate_archive_root,
    serve_static_with_byterange_support,
)
from archivebox.misc.util import (
    base_url,
    equivalent_urls,
    filter_queryset_by_uuid_substring,
    is_public_target,
    sanitize_html_text,
    uri_to_iri,
    validate_url,
    without_fragment,
)
from archivebox.plugins.discovery import (
    plugins,
    discover_plugin_configs,
    get_plugin_default_output_path,
    get_screenshot_filenames,
    get_plugin_name,
    get_plugin_template,
    get_snapshot_role_names,
    plugin_has_custom_full_response,
    serve_plugin_static_asset,
    get_snapshot_canonical_html,
    plugin_modules,
    get_saved_page_roots,
)
from archivebox.plugins.forms import build_required_binary_url_lookup, get_plugin_config_binary_urls
from archivebox.personas.models import Persona
from archivebox.plugins.views import get_config_definition_link
from archivebox.progressmonitor.views import live_progress_view
from archivebox.progressmonitor.collection import collection_summary
from archivebox.search.config import (
    get_search_mode,
    get_search_mode_backend,
    get_search_mode_base,
    get_search_mode_options,
)
from archivebox.search.query import url_search_q
from django_abx_search.backends import normalize_uuid, ranked_page_ids
from django_abx_search.stream import search_row_cursor
from archivebox.search.views import (
    get_cached_search_state,
    snapshot_search_queryset,
    streamed_page_ids,
)


@never_cache
def csrf_failure(request: HttpRequest, reason: str = "") -> HttpResponse:
    # First-run setup and another tab's login can invalidate the displayed form.
    # Discard the rejected POST and get a new form/cookie; never resubmit credentials
    # or turn an origin/referer rejection into an accepted login.
    match = request.resolver_match
    if request.method == "POST" and match and match.view_name in {"admin:login", "account_login"} and reason.startswith("CSRF "):
        from django.contrib.auth import REDIRECT_FIELD_NAME
        from django.urls import reverse

        query = QueryDict(mutable=True)
        destination = request.POST.get(REDIRECT_FIELD_NAME) or request.GET.get(REDIRECT_FIELD_NAME)
        if destination and url_has_allowed_host_and_scheme(
            destination,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        ):
            query[REDIRECT_FIELD_NAME] = destination
        url = reverse(match.view_name)
        return redirect(f"{url}?{query.urlencode(safe='/')}" if query else url)
    return django_csrf_failure(request, reason=reason)


def _files_index_target(snapshot: Snapshot, archivefile: str | None) -> str:
    target = archivefile or ""
    if target == "index.html":
        target = ""
    fullpath = Path(snapshot.output_dir) / target
    if fullpath.is_file():
        target = str(Path(target).parent)
        if target == ".":
            target = ""
    return target


def _find_snapshot_by_ref(snapshot_ref: str, *, request: HttpRequest | None = None, card: bool = False) -> Snapshot | None:
    lookup = get_snapshot_lookup_key(snapshot_ref)
    if not lookup:
        return None

    # Every asset/range request needs the owner, but not the crawl's potentially
    # huge intake text, saved plugin configuration, or notes. Keep the same
    # projection as serving files by original domain so these are not decoded per asset.
    snapshots = Snapshot.objects.select_related("crawl", "crawl__created_by").defer("crawl__urls", "crawl__config", "crawl__notes")

    if len(lookup) == 12 and "-" not in lookup:
        if card:
            # Cards need the live permission and canonical URL, not the user's
            # authentication fields or the full crawl and snapshot metadata.
            snapshots = snapshots.only(
                "id",
                "permissions",
                "url",
                "timestamp",
                "fs_version",
                "bookmarked_at",
                "created_at",
                "downloaded_at",
                "output_size",
                "crawl__created_by__username",
            )
        # Every cold thumbnail/snapshot host must seek, not scan all snapshot IDs.
        # Read the live row so permission changes and new collisions apply now.
        return snapshots.filter(id__suffix=lookup).order_by("-created_at", "-downloaded_at").first()

    try:
        return snapshots.get(pk=lookup)
    except (Snapshot.DoesNotExist, ValidationError):
        # Short references are valid route inputs but not complete UUIDs.
        snapshot = discoverable_snapshots_queryset(request, snapshots.filter(id__startswith=lookup)).first()
        if snapshot is not None:
            snapshot.matched_by_prefix = True  # UUIDv7 prefixes are guessable timestamps: not an unlisted link
        return snapshot


def _admin_login_redirect_or_forbidden(request: HttpRequest):
    if get_request_config(request).CONTROL_PLANE_ENABLED:
        return redirect(f"/admin/login/?next={request.path}")
    return HttpResponseForbidden("ArchiveBox is running with the control plane disabled in this security mode.")


SNAPSHOT_AUTH_SALT = "archivebox.private-snapshot-replay.v2"
# WHY: grants travel in URLs (history, proxy logs) and must expire after
# SNAPSHOT_GRANT_MAX_AGE. A distinct salt stops a captured grant from being
# presented directly as the long-lived snapshot cookie.
SNAPSHOT_GRANT_SALT = "archivebox.private-snapshot-replay-grant.v1"
SNAPSHOT_COOKIE_PREFIX = f"archivebox_replay_{CONSTANTS.COLLECTION_ID}_"
SNAPSHOT_GRANT_MAX_AGE = 60


def _snapshot_cookie_name(snapshot: Snapshot) -> str:
    return f"{SNAPSHOT_COOKIE_PREFIX}{str(snapshot.id).replace('-', '')[-12:]}"


def _clean_snapshot_next(path: str | None) -> str:
    """Only allow same-snap relative snapshot paths; grants must never redirect off-host."""
    path = f"/{(path or 'index.html').lstrip('/')}"
    parsed = urlparse(path)
    if parsed.scheme or parsed.netloc or path.startswith("//"):
        return "/index.html"
    return path


def _snapshot_user(request, payload: dict, snapshot: Snapshot) -> User | None:
    """Recheck the session or restricted read permission backing a snapshot cookie.

    Archived pages can execute hostile JS, so admin cookies stay host-only on admin.*.
    The snap host gets only an opaque reference to a server-side snapshot session.
    That row contains no Django login fields, so its key cannot authenticate to
    admin. The original admin session key and auth hash never leave the server.
    Every request checks that both sessions are unexpired and the original admin
    session still authorizes this snapshot.
    Logout, session expiry, user deletion/deactivation, or password auth-hash rotation all
    make the snapshot cookie inert without needing admin.* to delete a cookie on snap-*.
    """
    # Snapshot cookies and pending grants outlive a change of mode or BASE_URL.
    # Neither may restore an identity on a host restricted to anonymous reads.
    if not get_request_config(request).CONTROL_PLANE_ENABLED or getattr(request, "archivebox_public_alias", False):
        return None
    if payload.get("snapshot_id") != str(snapshot.id):
        return None
    if "api_token" in payload:
        from archivebox.api.auth import shared_snapshot_queryset
        from archivebox.api.models import APIToken

        # The search, click and asset requests can straddle a disconnect or
        # a change to a smart folder. A snapshot cookie cannot outlive access.
        request.archivebox_revalidate_snapshot = True
        token = APIToken.objects.select_related("created_by").filter(pk=payload["api_token"]).first()
        allowed = shared_snapshot_queryset(request, token) if token else None
        return token.created_by if token and allowed is not None and allowed.filter(pk=snapshot.pk).exists() else None
    try:
        snapshot_session = Session.objects.get(session_key=str(payload.get("replay_session") or ""), expire_date__gt=timezone.now())
        grant = snapshot_session.get_decoded().get("replay")
        if not isinstance(grant, dict) or grant.get("snapshot_id") != str(snapshot.id):
            return None
        if grant.get("original_domain") != payload.get("original_domain"):
            return None
        session = Session.objects.get(session_key=str(grant.get("session_key") or ""), expire_date__gt=timezone.now())
        session_data = session.get_decoded()
        user_id = str(session_data.get(SESSION_KEY) or "")
        auth_hash = str(session_data.get(HASH_SESSION_KEY) or "")
        user = cast(User, get_user_model().objects.get(pk=user_id))
    except (Session.DoesNotExist, get_user_model().DoesNotExist, KeyError, TypeError, ValueError):
        return None
    # A snapshot host has no Django user cookie. Carry the cache decision,
    # never the admin identity, across the snapshot authorization boundary.
    if not user.is_superuser:
        request.archivebox_revalidate_snapshot = True
    if (
        str(grant.get("user_id")) == user_id
        and str(grant.get("auth_hash") or "") == auth_hash
        and user.is_active
        and can_read_private_snapshot(user, snapshot)
        and auth_hash == user.get_session_auth_hash()
    ):
        return user
    return None


def snapshot_token_url(request, snapshot, *, thumbnail=False):
    # The browser only receives the normal, snapshot URL.
    # Keep the bearer credential on the authenticated API connection.
    payload = {"snapshot_id": str(snapshot.pk), "api_token": str(request._api_token.pk), "thumbnail": thumbnail}
    target = build_snapshot_url(str(snapshot.pk), "_auth", request=request)
    return f"{target}?grant={signing.dumps(payload, salt=SNAPSHOT_GRANT_SALT)}"


def _has_snapshot_cookie(request: HttpRequest, snapshot: Snapshot) -> bool:
    value = request.COOKIES.get(_snapshot_cookie_name(snapshot))
    if not value:
        return False
    try:
        payload = signing.loads(value, salt=SNAPSHOT_AUTH_SALT, max_age=settings.SESSION_COOKIE_AGE)
    except signing.BadSignature:
        return False
    return isinstance(payload, dict) and _snapshot_user(request, payload, snapshot) is not None


def _private_snapshot_auth_redirect(request: HttpRequest, snapshot: Snapshot, path: str = "", *, preserve_query: bool = True):
    next_path = _clean_snapshot_next(path or "index.html")
    if preserve_query and request.META.get("QUERY_STRING"):
        next_path = f"{next_path}?{request.META['QUERY_STRING']}"
    target = build_admin_url(
        f"/admin/core/snapshot/auth/?snapshot={snapshot.id}&next={quote(next_path, safe='')}",
        request=request,
    )
    return redirect(target)


def _snapshot_auth_response(request: HttpRequest, snapshot: Snapshot):
    try:
        payload = signing.loads(str(request.GET.get("grant") or ""), salt=SNAPSHOT_GRANT_SALT, max_age=SNAPSHOT_GRANT_MAX_AGE)
    except signing.BadSignature:
        return _private_snapshot_auth_redirect(request, snapshot, "index.html", preserve_query=False)

    if not isinstance(payload, dict) or _snapshot_user(request, payload, snapshot) is None:
        return _private_snapshot_auth_redirect(request, snapshot, "index.html", preserve_query=False)

    # A thumbnail is served directly. It must never mint a snapshot cookie.
    if payload.get("thumbnail"):
        from archivebox.core.list_results_util import load_snapshot_list_results
        from archivebox.misc.serve_static import screenshot_thumbnail

        summary = load_snapshot_list_results([snapshot], images_only=True, grid=True)[snapshot.pk]
        setattr(request, "archivebox_snapshot", snapshot)
        for _, path in summary.thumbnail_image_paths:
            if image := screenshot_thumbnail(request, path, snapshot.output_dir):
                image["Cache-Control"] = "private, no-store"
                return image
        raise Http404
    delegated = "api_token" in payload
    response = redirect("./" if delegated else _clean_snapshot_next(request.GET.get("next")))
    response["Referrer-Policy"] = "no-referrer"
    response["Cache-Control"] = "private, no-store"
    cookie_value = signing.dumps(payload, salt=SNAPSHOT_AUTH_SALT)
    response.set_cookie(
        _snapshot_cookie_name(snapshot),
        cookie_value,
        path=request.path.removesuffix("_auth") if delegated else "/",
        max_age=settings.SESSION_COOKIE_AGE,
        secure=request.is_secure(),
        httponly=True,
        samesite="Lax",
    )
    return response


class SnapshotAuthView(View):
    """Session handoff that lets a snap host mint its own snapshot cookie.

    admin.* cannot set a host-only cookie for snap-* (browsers forbid that), and
    widening the real Django session cookie to *.archivebox.localhost would let XSS
    in saved pages hit the admin UI. Instead admin.* proves the user is logged in
    with a short URL grant, then snap-* validates it and sets a snap-host-only cookie.
    """

    def get(self, request: HttpRequest):
        if not request.user.is_authenticated:
            return redirect(f"{build_admin_url('/admin/login/', request=request)}?next={quote(request.get_full_path(), safe='')}")

        snapshot = _find_snapshot_by_ref(str(request.GET.get("snapshot") or ""), request=request)
        if not snapshot or not can_read_private_snapshot(request.user, snapshot):
            raise Http404

        requested_domain = request.GET.get("original_domain")
        original_domain = urlsplit(snapshot.url).hostname if requested_domain else None
        if requested_domain and (
            not original_domain
            or requested_domain != original_domain
            or original_domain in {"admin", "web", "api"}
            or is_snapshot_subdomain(original_domain)
        ):
            raise Http404

        # Signed JSON is readable, not encrypted. Store the privileged session
        # reference only server-side; resubmit credentials carry an opaque key to
        # this separate row, which deliberately has no Django auth session keys.
        snapshot_session = SessionStore()
        snapshot_session["replay"] = {
            "snapshot_id": str(snapshot.id),
            "user_id": str(request.user.pk),
            "session_key": request.session.session_key,
            "auth_hash": cast(User, request.user).get_session_auth_hash(),
            **({"original_domain": original_domain} if original_domain else {}),
        }
        snapshot_session.set_expiry(request.session.get_expiry_date())
        snapshot_session.create()
        payload = {"snapshot_id": str(snapshot.id), "replay_session": snapshot_session.session_key}
        if original_domain:
            payload["original_domain"] = original_domain
        grant = signing.dumps(payload, salt=SNAPSHOT_GRANT_SALT)
        next_path = _clean_snapshot_next(request.GET.get("next"))
        target = build_snapshot_url(str(snapshot.id), "_auth", request=request, config=get_request_config(request))
        if original_domain:
            target = build_original_url(original_domain, "_archivebox/auth", request=request)
        snapshot_origin = urlsplit(target)
        destination = f"{target}?grant={quote(grant, safe='')}&next={quote(next_path, safe='')}"
        if original_domain:
            destination += f"&snapshot={snapshot.id}"
        if not url_has_allowed_host_and_scheme(
            destination,
            allowed_hosts={snapshot_origin.netloc},
            require_https=snapshot_origin.scheme == "https",
        ):
            raise Http404
        return redirect(destination)


class HomepageView(View):
    def get(self, request):
        request_config = get_request_config(request)
        # Staff with unrelated model permissions still use the public library
        # to browse published and explicitly shared captures.
        if request.user.is_authenticated and not can_view_snapshots(request) and request_config.CONTROL_PLANE_ENABLED:
            return redirect("public-index")
        if not request_config.BASE_URL:
            return _admin_login_redirect_or_forbidden(request)

        if request.user.is_authenticated and request_config.CONTROL_PLANE_ENABLED:
            return redirect("/admin/core/snapshot/")

        if request_config.PUBLIC_INDEX:
            return redirect("public-index")

        return _admin_login_redirect_or_forbidden(request)


class SnapshotView(View):
    # render static html index from filesystem archive/<timestamp>/index.html

    @staticmethod
    def find_snapshots_for_url(path: str, *, allow_fallback: bool = True):
        """Return a queryset of snapshots matching a URL-ish path. URL only — never tries ID matching.

        Use ``find_snapshots_for_id`` separately if you also want to match by snapshot UUID.
        """

        def _fragmentless_url_query(url: str) -> Q:
            from archivebox.misc.db import is_postgres

            canonical = without_fragment(url)
            if not is_postgres():
                # Use a range comparison (url >= 'canonical#' AND url < 'canonical#\U0010ffff')
                # instead of LIKE/__startswith — SQLite's case-insensitive LIKE bypasses the
                # url index and forces a full-table scan over ~1M rows (~250ms). The range
                # form lets SQLite use a MULTI-INDEX OR and stays under 1ms.
                return Q(url=canonical) | (Q(url__gte=f"{canonical}#") & Q(url__lt=f"{canonical}#\U0010ffff"))
            # On postgres the range trick is unsafe: linguistic (ICU/libc) collations
            # don't compare '#'-suffixed strings bytewise, so the range can miss rows.
            # startswith compiles to LIKE 'prefix%' with wildcards escaped, which is
            # correct under any collation and uses the url pattern-ops index.
            return Q(url=canonical) | Q(url__startswith=f"{canonical}#")

        def _equivalent_url_query(url: str) -> Q:
            # Django hands us the decoded path (/über) while the snapshot may
            # be stored encoded (/%C3%BCber) or with an IDNA host; match all.
            variants = [_fragmentless_url_query(variant) for variant in equivalent_urls(url)]
            return reduce(operator.or_, variants)

        normalized = without_fragment(path)
        if path.startswith(("http://", "https://")):
            # exact url match (indexed) — fastest path
            qs = Snapshot.objects.filter(_equivalent_url_query(path))
            if not allow_fallback or qs.exists():
                return qs
            normalized = normalized.split("://", 1)[1]

        # try exact match on full url (without scheme)
        qs = Snapshot.objects.filter(
            _equivalent_url_query("http://" + normalized) | _equivalent_url_query("https://" + normalized),
        )
        if qs.exists():
            return qs

        # fall back to match on exact base_url
        base = base_url(normalized)
        qs = Snapshot.objects.filter(
            _fragmentless_url_query("http://" + base) | _fragmentless_url_query("https://" + base),
        )
        if qs.exists():
            return qs

        # fall back to matching base_url as prefix
        return Snapshot.objects.filter(Q(url__startswith="http://" + base) | Q(url__startswith="https://" + base))

    @staticmethod
    def find_snapshots_for_id(slug: str, *, request: HttpRequest | None = None):
        """Return a queryset of snapshots matching a (possibly truncated) UUID via prefix or suffix.

        Strips non-hex characters from ``slug`` (so input with or without hyphens both work).
        Requires at least 8 hex chars — shorter inputs return an empty queryset to avoid
        scanning the entire snapshots table on too-broad matches.
        """
        snapshots = filter_queryset_by_uuid_substring(Snapshot.objects.all(), slug)
        if request is None:
            return snapshots
        try:
            UUID(slug)
        except ValueError:
            # Incomplete IDs discover captures; they are not unlisted links.
            return discoverable_snapshots_queryset(request, snapshots)
        return discoverable_snapshots_queryset(request, snapshots, direct=True)

    @staticmethod
    def render_live_index(request, snapshot):
        if request.GET.get("format") == "link":
            return timemap_response(request, snapshot)
        if path := request.GET.get("preview_metadata"):
            # Keep the request on this snapshot's detail route, including
            # private snapshot grants. Public readers have no admin session.
            from archivebox.core.list_results_util import snapshot_preview_metadata_response

            plugin, _, filename = path.partition("/")
            return snapshot_preview_metadata_response(request, snapshot, plugin, filename)
        if request.GET.get("discover_outputs") == "1":
            # Reuse the existing output discovery and card/badge classification.
            request.archivebox_cache_policy = "private"
            initial_context = snapshot.get_html_details_context(request=request)
            # The manifest can select a different tile or response for a plugin
            # already displayed. Keep the original card and its size exactly once.
            known_plugins = {get_plugin_name(output["name"]) for output in initial_context["archiveresults"]}
            context = snapshot.get_html_details_context(request=request, discover_files=True)
            context["archiveresults"] = [
                output for output in context["archiveresults"] if get_plugin_name(output["name"]) not in known_plugins
            ]
            response = render(request, "core/snapshot_output_cards.html", context)
            patch_cache_control(response, private=True, no_store=True)
            return response
        request.archivebox_cache_policy = "public" if snapshot.permissions == PERMISSIONS_PUBLIC else "private"
        with measure_snapshot_phase(request, "render"):
            # OUTER SNAPSHOT PAGE — DB ONLY. Never stat, open or restore archive
            # files or run slow/per-card queries here, including in template tags.
            # Every card waits for this response. Cards load their own files later.
            context = snapshot.get_html_details_context(request=request)
            # web.* only has the one-bit login hint. Never check the Django
            # session here. Keep personalized links out of shared snapshot caches.
            if context["admin_login_hint"]:
                request.archivebox_cache_policy = "private"
            response = render(request, "core/snapshot.html", context)
        return add_memento_headers(request, snapshot, response)

    def get(self, request, path):
        if path.startswith(("http://", "https://")):
            return timegate_response(request, path)
        snapshot = None

        try:
            slug, archivefile = path.split("/", 1)
        except (IndexError, ValueError):
            slug, archivefile = path.split("/", 1)[0], "index.html"

        # slug is a timestamp
        if slug.replace(".", "").isdigit():
            snapshots = None
            try:
                try:
                    try:
                        snapshot = Snapshot.objects.get(timestamp=slug)
                    except Snapshot.DoesNotExist:
                        snapshots = self.find_snapshots_for_id(slug, request=request)
                        snapshot = snapshots.get()
                    request.archivebox_cache_policy = "public" if snapshot.permissions == PERMISSIONS_PUBLIC else "private"
                    if not can_view_snapshot(request, snapshot):
                        return _private_snapshot_auth_redirect(request, snapshot, archivefile or "index.html")
                    canonical_base = snapshot.url_path
                    if canonical_base != snapshot.legacy_archive_path:
                        target_path = (
                            build_snapshot_detail_url(snapshot, request=request)
                            if not archivefile or archivefile == "index.html"
                            else build_snapshot_url(str(snapshot.id), archivefile, request=request)
                        )
                        query = request.META.get("QUERY_STRING")
                        if query:
                            target_path = f"{target_path}?{query}"
                        return add_memento_headers(request, snapshot, redirect(target_path))

                    if request.GET.get("files"):
                        request.archivebox_snapshot = snapshot
                        target_path = _files_index_target(snapshot, archivefile)
                        response = serve_static_with_byterange_support(
                            request,
                            target_path,
                            document_root=snapshot.output_dir,
                            show_indexes=True,
                            is_snapshot_file=True,
                        )
                        add_memento_headers(request, snapshot, response, primary=False)
                    elif archivefile in ("", "index.html"):
                        # Both the canonical extensionless URL and the legacy
                        # index.html URL render the live Django snapshot page.
                        response = self.render_live_index(request, snapshot)
                    else:
                        target = build_snapshot_url(str(snapshot.id), archivefile, request=request)
                        query = request.META.get("QUERY_STRING")
                        if query:
                            target = f"{target}?{query}"
                        return add_memento_headers(request, snapshot, redirect(target))
                    return response
                except Snapshot.DoesNotExist:
                    snapshots = discoverable_snapshots_queryset(request, Snapshot.objects.filter(timestamp__startswith=slug))
                    if snapshots.exists():
                        raise Snapshot.MultipleObjectsReturned
                    else:
                        raise
            except Snapshot.DoesNotExist:
                # Snapshot does not exist
                return HttpResponse(
                    format_html(
                        (
                            "<center><br/><br/><br/>"
                            "No Snapshot directories match the given timestamp/ID: <code>{}</code><br/><br/>"
                            'You can <a href="/add/" target="_top">add a new Snapshot</a>, or return to the <a href="/" target="_top">Main Index</a>'
                            "</center>"
                        ),
                        slug,
                        path,
                    ),
                    content_type="text/html",
                    status=404,
                )
            except Snapshot.MultipleObjectsReturned:
                # A choice list needs only link fields, never one copy of the
                # crawl intake and snapshot payload for every matching row.
                if snapshots is None:
                    snapshots = self.find_snapshots_for_id(slug, request=request)
                snapshot_hrefs = mark_safe("<br/>").join(
                    format_html(
                        '{} <a href="{}"><b><code>{}</code></b></a> {} <b>{}</b>',
                        snap.bookmarked_at.strftime("%Y-%m-%d %H:%M:%S"),
                        build_snapshot_detail_url(snap, request=request),
                        snap.timestamp,
                        snap.url,
                        snap.title_stripped[:64] or "",
                    )
                    for snap in snapshots.select_related("crawl__created_by")
                    .only("id", "url", "title", "timestamp", "bookmarked_at", "fs_version", "crawl__created_by__username")
                    .order_by("-bookmarked_at")
                    .iterator(chunk_size=128)
                )
                return HttpResponse(
                    format_html(
                        ("Multiple Snapshots match the given timestamp/ID <code>{}</code><br/><pre>"),
                        slug,
                    )
                    + snapshot_hrefs
                    + mark_safe('</pre><br/>Choose a Snapshot to proceed or go back to the <a href="/" target="_top">Main Index</a>'),
                    content_type="text/html",
                    status=404,
                )
            except Http404:
                assert snapshot  # (Snapshot.DoesNotExist is already handled above)

                # Snapshot dir exists but file within does not e.g. 124235.324234/screenshot.png
                return HttpResponse(
                    format_html(
                        """
                        <html><head>
                        <title>Snapshot Not Found</title>
                        </head><body>
                        <center><br/><br/><br/>
                        Snapshot <a href="{}" target="_top"><b><code>[{}]</code></b></a>: <a href="{}" target="_blank" rel="noreferrer">{}</a><br/>
                        was queued on {}, but no files have been saved yet in:<br/><b><a href="{}" target="_top"><code>{}</code></a><code>/{}</code></b><br/><br/>
                        It's possible {} during the last capture on {},<br/>or that the archiving process has not completed yet.<br/>
                        <pre><code># run this cmd to finish/retry archiving this Snapshot</code><br/>
                        <code style="user-select: all; color: #333">archivebox update -t timestamp {}</code></pre><br/><br/>
                        <div class="text-align: left; width: 100%; max-width: 400px">
                        <i><b>Next steps:</i></b><br/>
                        - list all the <a href="{}" target="_top">Snapshot files <code>.*</code></a><br/>
                        - view the <a href="{}" target="_top">Snapshot <code>./index.html</code></a><br/>
                        - go to the <a href="/admin/core/snapshot/{}/change/" target="_top">Snapshot admin</a> to edit<br/>
                        - go to the <a href="/admin/core/snapshot/?id__exact={}" target="_top">Snapshot actions</a> to re-archive<br/>
                        - or return to <a href="/" target="_top">the main index...</a></div>
                        </center>
                        </body></html>
                        """,
                        build_snapshot_detail_url(snapshot, request=request),
                        snapshot.timestamp,
                        snapshot.url,
                        snapshot.url,
                        str(snapshot.bookmarked_at).split(".")[0],
                        build_snapshot_files_url(str(snapshot.id), request=request),
                        snapshot.timestamp,
                        archivefile if str(archivefile) != "None" else "",
                        f"the {archivefile} resource could not be fetched"
                        if str(archivefile) != "None"
                        else "the original site was not available",
                        str(snapshot.bookmarked_at).split(".")[0],
                        snapshot.timestamp,
                        build_snapshot_files_url(str(snapshot.id), request=request),
                        build_snapshot_detail_url(snapshot, request=request),
                        snapshot.pk,
                        snapshot.id,
                    ),
                    content_type="text/html",
                    status=404,
                )

        # slug is either a URL or a (possibly truncated) snapshot UUID
        def _resolve_snapshots_for_slug(slug: str):
            # full URLs go straight to the url-only path (fast, indexed)
            if "://" in slug:
                return discoverable_snapshots_queryset(request, SnapshotView.find_snapshots_for_url(slug, allow_fallback=False))
            # short uuid-shaped slugs (>=8 hex chars after stripping non-hex) try id matching first
            id_qs = SnapshotView.find_snapshots_for_id(slug, request=request)
            if id_qs.exists():
                return id_qs
            return discoverable_snapshots_queryset(request, SnapshotView.find_snapshots_for_url(slug))

        snapshots = _resolve_snapshots_for_slug(path).select_related("crawl__created_by").defer("crawl__urls")
        try:
            if "://" in path:
                snapshot = snapshots.order_by("-bookmarked_at").first()
                if snapshot is None:
                    # Fetch the exact match once before trying legacy URL
                    # fallbacks; an exists() probe followed by the same lookup
                    # needlessly doubled reads on every normal redirect.
                    snapshots = (
                        discoverable_snapshots_queryset(request, self.find_snapshots_for_url(path))
                        .select_related("crawl__created_by")
                        .defer("crawl__urls")
                    )
                    snapshot = snapshots.order_by("-bookmarked_at").first()
                if snapshot is None:
                    raise Snapshot.DoesNotExist
            else:
                snapshot = snapshots.get()
        except Snapshot.DoesNotExist:
            return HttpResponse(
                format_html(
                    (
                        "<center><br/><br/><br/>"
                        "No Snapshots match the given url: <code>{}</code><br/><br/><br/>"
                        'Return to the <a href="/" target="_top">Main Index</a>, or:<br/><br/>'
                        '+ <i><a href="/add/?url={}" target="_top">Add a new Snapshot for <code>{}</code></a><br/><br/></i>'
                        "</center>"
                    ),
                    base_url(path),
                    path if "://" in path else f"https://{path}",
                    path,
                ),
                content_type="text/html",
                status=404,
            )
        except Snapshot.MultipleObjectsReturned:
            snapshot_hrefs = mark_safe("<br/>").join(
                format_html(
                    '{} <code style="font-size: 0.8em">{}</code> <a href="{}"><b><code>{}</code></b></a> {} <b>{}</b>',
                    snap.bookmarked_at.strftime("%Y-%m-%d %H:%M:%S"),
                    str(snap.id)[:8],
                    build_snapshot_detail_url(snap, request=request),
                    snap.timestamp,
                    snap.url,
                    snap.title_stripped[:64] or "",
                )
                for snap in snapshots.select_related("crawl__created_by")
                .only("id", "url", "title", "timestamp", "bookmarked_at", "fs_version", "crawl__created_by__username")
                .order_by("-bookmarked_at")
                .iterator(chunk_size=128)
            )
            return HttpResponse(
                format_html(
                    ("Multiple Snapshots match the given URL <code>{}</code><br/><pre>"),
                    base_url(path),
                )
                + snapshot_hrefs
                + mark_safe('</pre><br/>Choose a Snapshot to proceed or go back to the <a href="/" target="_top">Main Index</a>'),
                content_type="text/html",
                status=404,
            )

        target_path = build_snapshot_detail_url(snapshot, request=request)
        query = request.META.get("QUERY_STRING")
        if query:
            target_path = f"{target_path}?{query}"
        return add_memento_headers(request, snapshot, redirect(target_path))


class SnapshotPathView(View):
    """Serve snapshots by the new URL scheme: /<username>/<YYYYMMDD>/<domain>/<uuid>/..."""

    def get(
        self,
        request,
        username: str,
        date: str | None = None,
        domain: str | None = None,
        snapshot_id: str | None = None,
        path: str = "",
        url: str | None = None,
    ):
        if username == "system":
            return redirect(request.path.replace("/system/", "/web/", 1))

        if date and domain and domain == date:
            raise Http404
        mark_snapshot_phase(request, "snapshot_route")

        requested_url = url
        if not requested_url and domain and domain.startswith(("http://", "https://")):
            requested_url = domain

        snapshot = None
        # Domain aliases examine many candidates. Joining the shared intake
        # once per snapshot can allocate gigabytes for a tiny redirect.
        snapshots_qs = discoverable_snapshots_queryset(
            request,
            Snapshot.objects.select_related("crawl", "crawl__created_by").defer("crawl__urls"),
        )
        if snapshot_id:
            snapshot = _find_snapshot_by_ref(snapshot_id, request=request)
            if snapshot and not can_view_snapshot(request, snapshot):
                return _private_snapshot_auth_redirect(request, snapshot, path or "index.html")
        else:
            # fuzzy lookup by date + domain/url (most recent)
            username_lookup = "system" if username == "web" else username
            if requested_url:
                qs = discoverable_snapshots_queryset(
                    request,
                    SnapshotView.find_snapshots_for_url(requested_url)
                    .select_related("crawl", "crawl__created_by")
                    .defer("crawl__urls")
                    .filter(
                        crawl__created_by__username=username_lookup,
                    ),
                )
            else:
                qs = snapshots_qs.filter(crawl__created_by__username=username_lookup)

            if date:
                try:
                    if len(date) == 4:
                        qs = qs.filter(bookmarked_at__year=int(date))
                    elif len(date) == 6:
                        qs = qs.filter(bookmarked_at__year=int(date[:4]), bookmarked_at__month=int(date[4:6]))
                    elif len(date) == 8:
                        qs = qs.filter(
                            bookmarked_at__year=int(date[:4]),
                            bookmarked_at__month=int(date[4:6]),
                            bookmarked_at__day=int(date[6:8]),
                        )
                except ValueError:
                    pass

            if requested_url:
                snapshot = qs.order_by("-bookmarked_at", "-created_at", "-timestamp").first()
            else:
                requested_domain = domain or ""
                if requested_domain.startswith(("http://", "https://")):
                    requested_domain = Snapshot.extract_domain_from_url(requested_domain)
                else:
                    requested_domain = Snapshot.extract_domain_from_url(f"https://{requested_domain}")

                # Sort and scan only identities and URLs: streaming full joined
                # rows still makes SQLite sort their large payloads. Fetch one
                # model afterward, with no cursor held while serving files.
                candidates_qs = qs.order_by("-bookmarked_at", "-created_at").values_list("pk", "url")
                with closing(cast(Generator, candidates_qs.iterator(chunk_size=128))) as candidates:
                    matched_pk = next(
                        (pk for pk, candidate_url in candidates if Snapshot.extract_domain_from_url(candidate_url) == requested_domain),
                        None,
                    )
                if matched_pk is not None:
                    snapshot = qs.filter(pk=matched_pk).first()
                else:
                    snapshot = qs.order_by("-bookmarked_at", "-created_at", "-timestamp").first()

        if not snapshot:
            return HttpResponse(
                format_html(
                    (
                        "<center><br/><br/><br/>"
                        "No Snapshots match the given id or url: <code>{}</code><br/><br/><br/>"
                        'Return to the <a href="/" target="_top">Main Index</a>'
                        "</center>"
                    ),
                    snapshot_id or requested_url or domain,
                ),
                content_type="text/html",
                status=404,
            )

        request.archivebox_cache_policy = "public" if snapshot.permissions == PERMISSIONS_PUBLIC else "private"
        canonical_base = snapshot.url_path
        if date:
            requested_base = f"{username}/{date}/{domain or url or ''}"
        else:
            requested_base = f"{username}/{domain or url or ''}"
        if snapshot_id:
            requested_base = f"{requested_base}/{snapshot_id}"
        if canonical_base != requested_base:
            target = f"/{canonical_base}"
            if path:
                target = f"{target}/{path}"
            query = request.META.get("QUERY_STRING")
            if query:
                target = f"{target}?{query}"
            return add_memento_headers(request, snapshot, redirect(target))

        archivefile = path or "index.html"
        if archivefile != "index.html" and not request.GET.get("files"):
            target = build_snapshot_url(str(snapshot.id), archivefile, request=request)
            query = request.META.get("QUERY_STRING")
            if query:
                target = f"{target}?{query}"
            return add_memento_headers(request, snapshot, redirect(target))

        mark_snapshot_phase(request, "snapshot_entry")
        if request.GET.get("files"):
            request.archivebox_snapshot = snapshot
            target_path = _files_index_target(snapshot, archivefile)
            response = serve_static_with_byterange_support(
                request,
                target_path,
                document_root=snapshot.output_dir,
                show_indexes=True,
                is_snapshot_file=True,
            )
            return add_memento_headers(request, snapshot, response, primary=False)

        if archivefile == "index.html":
            return SnapshotView.render_live_index(request, snapshot)

        return serve_static_with_byterange_support(
            request,
            archivefile,
            document_root=snapshot.output_dir,
            show_indexes=True,
            is_snapshot_file=True,
        )


def _safe_archive_relpath(path: str) -> str | None:
    if not path:
        return ""
    cleaned = posixpath.normpath(path)
    cleaned = cleaned.lstrip("/")
    if cleaned.startswith("..") or "/../" in f"/{cleaned}/":
        return None
    return cleaned


@lru_cache(maxsize=4)
def _output_manifest_paths(plugin: str, output_str: str, manifest: str) -> tuple[dict[str, dict[str, Any]], str | None]:
    # An asset burst shares a fallback selection, even when every URL differs.
    # Key by the exact DB text: rewrites need not bump modified_at. Keep only
    # the keys and the bit used by _resolve_output_file_path, never ORM rows.
    files = ArchiveResult._output_file_map(json.loads(manifest))
    primary = ArchiveResult.resolve_embed_path(plugin, output_str, files)
    root = {"root_relative": True}
    relative: dict[str, Any] = {}
    return {key: root if info.get("root_relative") else relative for key, info in files.items()}, primary


def _resolve_archiveresult_relpath(
    snapshot: Snapshot,
    rel_path: str,
    *,
    include_all_files: bool = False,
) -> tuple[str, ArchiveResult | None, tuple[str, ...]]:
    """Resolve a declared output path and its exact historical fallbacks."""
    parts = Path(rel_path).parts
    if len(parts) < 2:
        for provider in get_snapshot_role_names("primary_preview"):
            if get_plugin_default_output_path(provider) == f"{provider}/{rel_path}":
                return rel_path, None, tuple(name for name in get_screenshot_filenames(provider) if name != rel_path)
        return rel_path, None, ()

    plugin = parts[0]
    plugin_relpath = posixpath.join(*parts[1:])
    # Old links name the viewport even when only a JPEG or first page
    # survives. Never substitute a different page for an explicit numbered URL.
    alternatives = get_screenshot_filenames(plugin) if get_plugin_default_output_path(plugin) == rel_path else ()
    from archivebox.core.list_results_util import _LinkManifest
    from archivebox.plugins.discovery import plugin_output_is_text

    results_query = ArchiveResult.objects.filter(
        snapshot=snapshot,
        plugin=plugin,
        status=ArchiveResult.StatusChoices.SUCCEEDED,
    )
    # Reuse the list-page projection: explicit primary outputs need only their
    # own metadata. Include both requested keys to preserve legacy precedence.
    # Text outputs and rows without a declared primary still need the complete
    # manifest for the normal fallback selector.
    # Older SQLite versions cannot address quoted object keys reliably.
    project_manifest = (
        not include_all_files
        and not alternatives
        and not plugin_output_is_text(plugin)
        and not (connection.vendor == "sqlite" and '"' in plugin_relpath)
    )
    if project_manifest:
        results_query = results_query.annotate(
            _primary_output_files=_LinkManifest("output_files", "plugin", "output_str", requested_paths=(plugin_relpath, rel_path)),
        )
    results = list(
        results_query.only("plugin", "output_str", "modified_at", *(() if project_manifest else ("output_files",))),
    )
    if len(results) > 1:
        # A later publication can replace the same path. Break ties by UUID
        # without asking the database to sort potentially large manifests.
        results.sort(key=operator.attrgetter("modified_at", "pk"), reverse=True)
    if not results or (alternatives and not any(result.output_files for result in results)):
        fallbacks = (plugin_relpath,) if get_plugin_default_output_path(plugin) == rel_path else ()
        if alternatives:
            fallbacks += tuple(f"{plugin}/{name}" for name in alternatives if name != plugin_relpath)
            # Only the original server plugin predates per-plugin directories.
            if plugin == get_plugin_name(plugin):
                fallbacks += tuple(name for name in alternatives if name != plugin_relpath)
        return rel_path, results[0] if results else None, fallbacks

    declared_paths: list[tuple[str, ArchiveResult]] = []
    historical_fallbacks: list[str] = []
    for result in results:
        # Bound both the number and size of retained inputs. Preview plugins
        # still get the complete, request-local metadata, as do oversized rows.
        if project_manifest and 64 * 1024 <= len(result._primary_output_files) <= 4 * 1024 * 1024 and len(result.output_str) <= 4096:
            output_files, result._render_embed_path = _output_manifest_paths(result.plugin, result.output_str, result._primary_output_files)
        elif project_manifest:
            output_files = result.output_file_map()
        else:
            result._render_output_file_map = output_files = ArchiveResult._output_file_map(result.output_files)
        for candidate in (plugin_relpath, rel_path):
            output_path = result.output_file_path(candidate, output_file_map=output_files)
            if output_path:
                declared_paths.append((output_path, result))

        # Partially migrated 0.7 rows can declare ``singlefile.html`` while
        # the old file still lives at SNAP_DIR/singlefile.html, without the
        # later root_relative metadata bit. Keep that one exact declared key as
        # a fallback after the normal path returns 404. Do not preflight either
        # path: the static response performs the only happy-path filesystem IO.
        if plugin_relpath in output_files and plugin_relpath not in historical_fallbacks:
            historical_fallbacks.append(plugin_relpath)

    for name in alternatives:
        if name == plugin_relpath:
            continue
        for result in results:
            if path := result.output_file_path(name, output_file_map=result._render_output_file_map):
                declared_paths.append((path, result))
                if name in result._render_output_file_map:
                    historical_fallbacks.append(name)

    if declared_paths:
        primary_path, primary_result = declared_paths[0]
        # Shared plugin directories can be declared by several lifecycle rows.
        # Use the row whose primary output is this path so its full card is
        # not rejected as an unrelated helper file from another hook.
        # Both spellings can resolve to the same row. Only compare primary
        # outputs when multiple rows actually claim the requested file.
        owners = dict.fromkeys(result for path, result in declared_paths if path == primary_path)
        if len(owners) > 1:
            primary_result = next((result for result in owners if result.embed_path() == primary_path), primary_result)
        fallbacks = tuple(
            dict.fromkeys(
                path for path in (*[path for path, _result in declared_paths[1:]], *historical_fallbacks) if path != primary_path
            ),
        )
        return primary_path, primary_result, fallbacks

    return rel_path, results[0], ()


def _output_card_plugin(request, result, path):
    """Only select an alternate template declared for this exact saved result."""
    from archivebox.plugins.discovery import matching_card_inputs

    name = request.GET["card"]
    if result.status != ArchiveResult.StatusChoices.SUCCEEDED or not matching_card_inputs(name, path, get_request_config(request)):
        raise Http404
    return name


def _plugin_full_preview_response(
    request: HttpRequest,
    snapshot: Snapshot,
    rel_path: str,
    result: ArchiveResult | None,
) -> HttpResponse | None:
    """Render a file previewer or a full card on the snapshot origin."""
    from archivebox.plugins.discovery import get_document_previewers, get_file_previewer
    from archivebox.search.language import FILETYPE_EXTENSIONS

    path_parts = Path(rel_path).parts
    plugin = get_plugin_name(result.plugin) if result else (path_parts[0] if len(path_parts) > 1 else "")
    # A playlist link can select any saved track, even one from another extractor.
    card = request.GET.get("card")
    media_preview = card == "ytdlp"
    if media_preview and Path(rel_path).suffix.lower() not in CONSTANTS.VIDEO_FILE_EXTS | FILETYPE_EXTENSIONS["audio"]:
        # The grid also includes extensionless responses identified by their saved MIME type.
        files = result.output_file_map() if result else {}
        info = files.get(rel_path) or files.get(rel_path.removeprefix(f"{plugin}/"), {})
        media_preview = str(info.get("mimetype")).lower().startswith(("video/", "audio/"))
    if media_preview:
        plugin = "ytdlp"
    elif result and card and card != plugin:
        plugin = _output_card_plugin(request, result, rel_path)
    # Previewer selection can already inspect the saved file. Resolve and
    # validate its root once under the same deadline as the preview itself.
    with measure_snapshot_phase(request, "output_lookup"):
        with measure_snapshot_io(request, "output_root_lookup") as operation:
            from archivebox.core.snapshot_timing import SNAPSHOT_PREHEADER_CANCELLED
            from archivebox.misc.file_lookup import SELECT_OUTPUT_ROOT, FileLookupCancelled, is_fuse_path

            candidates = snapshot.storage_path_candidates()
            select_root = getattr(request, "scope", {}).get(SELECT_OUTPUT_ROOT) if operation is not None else None
            if select_root is not None and len(candidates) > 1 and any(is_fuse_path(path) for path in candidates):
                if getattr(request, "scope")[SNAPSHOT_PREHEADER_CANCELLED]():
                    raise FileLookupCancelled
                document_root = select_root(candidates, operation)
            else:
                document_root = snapshot.output_dir
            if not candidates:
                raise Http404
            if document_root not in candidates:
                _validate_archive_root(request, candidates[0], document_root)
        _resolve_archive_path(document_root, rel_path, request=request)

    previewer = None
    if not media_preview and not (card and card == plugin):
        files = result.output_file_map() if result else {}
        info = files.get(rel_path) or files.get(rel_path.removeprefix(f"{plugin}/")) or {}
        previewer = get_file_previewer(
            rel_path,
            str(info.get("mimetype") or ""),
            root=document_root,
            view=request.GET.get("previewer"),
        )
        if previewer and not previewer[1]:
            return None
    template_str = get_plugin_template(*(previewer or (plugin, "full")), fallback=False)
    if not template_str:
        return None
    if not previewer and plugin_has_custom_full_response(plugin):
        # The plugin owns path selection and rendering for this full template.
        # Defer to the file-serving response hook so unrelated outputs from the
        # same plugin continue through their normal MIME-specific renderer.
        return None

    # A full card owns the main document and its alternate formats (for
    # example content.md/content.txt), not every file in an exported folder.
    if result and not previewer and not media_preview and (main_output := result.embed_path()):
        # A legacy viewport link still opens the whole capture. The raw
        # download keeps its original bytes, even for a scrolled viewport.
        cover = rel_path.removeprefix(f"{result.plugin}/") in get_screenshot_filenames(result.plugin)
        if not cover and Path(rel_path).with_suffix("") != Path(main_output).with_suffix(""):
            return None

    raw_query = request.GET.copy()
    raw_query.pop("preview", None)
    raw_query.pop("titlebar", None)
    # A sandboxed reader cannot reach its embedded frame to apply a theme.
    # Identify the selected document mode only on that frame's URL.
    if previewer and getattr(request, "archivebox_config").SHOULD_NEUTER_RISKY_REPLAY:
        mode = previewer[1].removeprefix("previewers/")
        if mode in get_document_previewers():
            raw_query["previewer"] = mode
    # Match encodeURIComponent on playlist paths, including literal ? and # in filenames.
    output_url = quote(request.path, safe="/!~*'()") if media_preview else request.path
    # A full card opened through an old PNG bookmark needs the resolved
    # image URL, including the snapshot prefix on single-host installations.
    covers = get_screenshot_filenames(plugin)
    if covers and output_url.endswith("/" + covers[0]) and Path(rel_path).name in covers:
        output_url = output_url.removesuffix(covers[0]) + Path(rel_path).name
    if raw_query:
        output_url = f"{output_url}?{raw_query.urlencode()}"

    from archivebox.core.templatetags.core_tags import render_plugin_full_document

    with measure_snapshot_phase(request, "render"):
        rendered = render_plugin_full_document(
            snapshot,
            rel_path,
            result,
            plugin=plugin,
            previewer=previewer,
            output_url=output_url,
            snapshot_details_url=build_snapshot_detail_url(snapshot, request=request),
            context={"request": request},
        )
    thumbnail = request.GET.get("titlebar") == "0" and not card and not request.GET.get("previewer")
    if request.GET.get("titlebar") == "0":
        from archivebox.core.templatetags.core_tags import CARD_TITLEBAR_STYLE, TITLEBAR_STYLE

        # Both embeds already have controls. Only thumbnail cards should clip
        # overflow. A full preview shares the snapshot's scrollbar.
        style = CARD_TITLEBAR_STYLE if thumbnail else TITLEBAR_STYLE
        rendered = rendered.replace("</head>", style + "</head>", 1)

    # The same generated document can open directly from an old bookmark or
    # inside the file browser. Both need to relay changes after data loads.
    # Leave thumbnails clipped and keep templates with their own sizing logic
    # (e.g. the article reader) in control of their nested documents.
    if (
        not thumbnail
        and (previewer or plugin in get_snapshot_role_names("files") or 'id="files"' in template_str)
        and "archivebox-preview-height" not in rendered
    ):
        from django.template.loader import render_to_string

        resize = render_to_string("includes/preview_height.html", {"plugin_preview": True, "request": request})
        rendered = rendered.replace("</body>", resize + "</body>", 1)
    response = HttpResponse(rendered, content_type="text/html; charset=utf-8")
    response.headers["Content-Disposition"] = cast(str, content_disposition_header(False, f"{Path(rel_path).stem}.html"))
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-ArchiveBox-Security-Mode"] = getattr(request, "archivebox_config").SERVER_SECURITY_MODE
    response.headers["Referrer-Policy"] = "no-referrer"
    # Full cards and previewers are trusted code, but must fetch saved data from the
    # isolated snapshot origin. The outer collection UI stays on web.*.
    response.headers["Content-Security-Policy"] = _trusted_snapshot_frame_csp(request)
    return response


def _trusted_snapshot_frame_csp(request: HttpRequest) -> str:
    # A trusted plugin frame on snap-* may be embedded by web.* or admin.*.
    # Archived HTML/JS/CSS is still served only inside that snapshot origin;
    # neither this CSP nor the frame grants it admin cookies or cross-snapshot
    # reads. In one-domain no-JS mode the hosts coincide, but archived scripts
    # remain blocked by the separate snapshot response policy.
    from archivebox.core.routes_util import get_public_viewer_origins

    viewer_origins = " ".join(get_public_viewer_origins(request=request))
    scripts = "script-src 'self' 'unsafe-inline' 'unsafe-eval' data: blob:; "
    if nonce := getattr(request, "archivebox_viewer_nonce", None):
        # Only scripts from the installed card/full template may execute.
        # The more specific element policy also blocks unrelated same-host
        # script URLs. An image fallback gets only its declared handler hash.
        hashes = " ".join(f"'sha256-{digest}'" for digest in sorted(getattr(request, "archivebox_viewer_handlers")))
        handlers = f"'unsafe-hashes' {hashes}" if hashes else "'none'"
        scripts = f"script-src 'self' 'nonce-{nonce}'; script-src-elem 'nonce-{nonce}'; script-src-attr {handlers}; "
    elif get_request_config(request).SHOULD_NEUTER_RISKY_REPLAY:
        # Extension viewers load installed JS modules. They receive no
        # permission to run inline code from interpolated file metadata.
        scripts = "script-src 'self'; script-src-attr 'none'; "
    return (
        "default-src 'self' data: blob:; "
        f"{scripts}"
        "style-src 'unsafe-inline' data: blob: 'self'; "
        "connect-src 'self' data: blob:; "
        "img-src 'self' data: blob:; "
        "media-src 'self' data: blob:; "
        "font-src 'self' data: blob:; "
        "frame-src 'self' data: blob:; "
        "worker-src 'self' blob:; "
        "object-src 'none'; "
        "base-uri 'none'; "
        "form-action 'none'; "
        f"frame-ancestors 'self' {viewer_origins};"
    )


def _plugin_card_document_response(request: HttpRequest, snapshot: Snapshot, result_id: str) -> HttpResponse:
    """Serve the existing card template from the snapshot origin, not web.*.

    srcdoc and inline card scripts inherit the containing page's origin. This
    frame route gives them same-origin access to this snapshot's saved files
    without opening CORS on raw archives or sharing the admin session cookie.
    The parent web page receives only the one-bit login hint; delete buttons
    navigate to admin.* for a real authenticated confirmation.
    """
    from archivebox.core.templatetags.core_tags import card_document

    try:
        result_pk = UUID(result_id)
    except (TypeError, ValueError):
        raise Http404 from None
    fragment, plugin = _archive_result_card(request, snapshot, result_pk)
    card_html = card_document(fragment, {"request": request}, plugin=plugin)
    if request.GET.get("_abx_thumbnail") == "1":
        # A painted card must cover the parent thumbnail's fallback letter.
        # Empty cards (such as a missing favicon after its onerror) stay transparent.
        thumbnail_style = "<style>body:has(> :not(style,script,link,meta,noscript,[hidden])){background-color:Canvas}</style>"
        card_html = card_html.replace("</head>", f"{thumbnail_style}</head>", 1)
    from archivebox.plugins.discovery import add_document_metadata

    response = HttpResponse(add_document_metadata(card_html, snapshot.url), content_type="text/html; charset=utf-8")
    response.headers["Content-Security-Policy"] = _trusted_snapshot_frame_csp(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    # All cards reference the same original, timestamp and set of enclosing
    # archives. Scanning every manifest again costs more than many cards.
    batch = getattr(request, "scope", {}).get("archivebox.card_batch")
    if batch is None or "snapshot" not in batch:
        return add_memento_headers(request, snapshot, response)
    if "memento" not in batch:
        add_memento_headers(request, snapshot, response)
        batch["memento"] = {k: response[k] for k in ("Link", "Memento-Datetime") if k in response}
    else:
        for name, value in batch["memento"].items():
            response[name] = value
    return response


def _archive_result_card(request, snapshot, result_pk):
    from archivebox.core.templatetags.core_tags import render_plugin_card_document

    # A unique lookup doesn't need the reverse manager's default ordering.
    # Reuse the authorized parent when the template traverses result.snapshot.
    try:
        result = ArchiveResult.objects.get(pk=result_pk, snapshot_id=snapshot.pk)
    except ArchiveResult.DoesNotExist:
        raise Http404 from None
    result.snapshot = snapshot
    # Both embed_path and the media list only need saved paths, sizes and
    # root_relative. Avoid reconstructing every OutputFile and recomputing
    # MIME totals for a manifest already in the current mapping format.
    files = result.output_files
    if isinstance(files, dict) and all(isinstance(info, dict) for info in files.values()):
        result._render_output_file_map = dict(sorted(files.items()))
    else:
        result._render_output_file_map = result.output_file_map()

    plugin = _output_card_plugin(request, result, result.embed_path()) if request.GET.get("card") else None
    fragment = render_plugin_card_document(
        template.Context({"request": request, "CONFIG": get_request_config(request, resolve_plugins=False)}),
        result,
        plugin=plugin,
    )
    return fragment, plugin or result.plugin


def _original_domain_user(request: HttpRequest, domain: str) -> User | None:
    """Resolve the viewer of the original host without logging in the snapshot request."""
    for name, value in request.COOKIES.items():
        if not name.startswith(SNAPSHOT_COOKIE_PREFIX):
            continue
        try:
            payload = signing.loads(value, salt=SNAPSHOT_AUTH_SALT, max_age=settings.SESSION_COOKIE_AGE)
        except signing.BadSignature:
            continue
        if not isinstance(payload, dict) or payload.get("original_domain") != domain:
            continue
        snapshot = _find_snapshot_by_ref(str(payload.get("snapshot_id") or ""), request=request)
        if snapshot and urlsplit(snapshot.url).hostname == domain and (user := _snapshot_user(request, payload, snapshot)):
            return user
    return None


def _visible_snapshots_for_domain(
    request: HttpRequest,
    domain: str,
    *,
    snapshot_id: UUID | None = None,
    raw: bool = False,
) -> list[Snapshot]:
    if not domain:
        return []

    requested_domain = domain.split(":", 1)[0].lower()
    roots = (f"http://{requested_domain}", f"https://{requested_domain}")
    domain_query = Q(url__in=roots)

    from archivebox.misc.db import is_postgres

    postgres = is_postgres()
    for root in roots:
        for separator in ("/", "?", "#", ":"):
            prefix = f"{root}{separator}"
            if postgres:
                domain_query |= Q(url__startswith=prefix)
            else:
                domain_query |= Q(url__gte=prefix, url__lt=f"{prefix}\U0010ffff")

    if raw and snapshot_id is not None:
        candidates = Snapshot.objects.filter(domain_query, pk=snapshot_id)
    else:
        # Resolve domain IDs before joining crawl/owner data. Otherwise SQLite can
        # choose a crawl-driven scan of the whole collection for every static asset.
        candidates = Snapshot.objects.filter(pk__in=Snapshot.objects.filter(domain_query).values("pk"))
    candidates = (
        candidates.select_related("crawl", "crawl__created_by")
        .defer("crawl__urls", "crawl__config", "crawl__notes")
        .order_by("-bookmarked_at", "-created_at", "-timestamp")
    )
    # A grant identifies the viewer, not the visibility of other captures on
    # this host. Check the whole domain in SQL before building rewritten links.
    viewer = _original_domain_user(request, requested_domain)
    setattr(request, "archivebox_original_authorized", viewer is not None)
    scope = request
    if viewer is not None:
        scope = copy(request)
        scope.user = viewer
    visible = discoverable_snapshots_queryset(scope, candidates, direct=raw and snapshot_id is not None)
    if snapshot_id is not None and not raw:
        # A preview may rewrite links to siblings. Only the explicitly named
        # file receives the additional unlisted direct-link permission.
        visible |= candidates.filter(pk=snapshot_id, permissions=PERMISSIONS_UNLISTED)
    return [
        snapshot
        for snapshot in visible
        # A coarse host: prefix also matches userinfo such as host:password@other.
        # Check the parsed hostname before granting access to any private row.
        if urlsplit(snapshot.url).hostname == requested_domain
    ]


def _url_alias_paths(request: HttpRequest, rel_path: str) -> list[str]:
    """Try the existing filename first, then the URL spellings used by saved aliases."""
    # Django decodes the path before routing. Re-quoting cannot reconstruct
    # optional escapes such as %28 or the original case of the hex digits.
    # Only use a raw suffix when it maps to exactly the authorized path.
    paths = [rel_path]
    raw = (getattr(request, "scope", {}).get("raw_path") or b"").decode("ascii", "replace")
    if not raw:
        raw = request.META.get("RAW_URI", "").partition("?")[0]
    if "%" in raw:
        parts = rel_path.split("/")
        suffix = raw.split("/")[-len(parts) :]
        if [unquote(part) for part in suffix] == parts:
            paths.append("/".join(suffix))

    # Some filesystems reject pipes, colons and asterisks. Preserve existing
    # escapes in the original URL and quote literal percent signs in decoded
    # names. Keep the older spelling for archives captured on POSIX.
    paths.append(quote(rel_path, safe="/!$&'()+,;=@[]:*"))
    for path in paths[1:]:
        paths.append(path.replace(":", "%3A").replace("*", "%2A").replace("|", "%7C"))
    return list(dict.fromkeys(paths))


def _latest_file_match(
    request: HttpRequest,
    snapshots: list[Snapshot],
    domain: str,
    rel_path: str,
) -> tuple[Snapshot, Path, Path] | None:
    if not domain or not rel_path:
        return None
    paths = [Path(path) for path in _url_alias_paths(request, rel_path)]
    for snapshot in snapshots:
        snapshot_root = Path(snapshot.output_dir)
        for output_root in get_saved_page_roots(snapshot_root, snapshot.url):
            for rel_to_root in paths:
                target = output_root / rel_to_root
                try:
                    available = _resolve_contained_path(snapshot_root.resolve(), target).exists()
                except (Http404, OSError, RuntimeError):
                    continue
                if available:
                    return snapshot, output_root, rel_to_root
    return None


def _latest_output_root(snapshots: list[Snapshot], domain: str) -> tuple[Snapshot, Path] | None:
    if not domain:
        return None
    for snapshot in snapshots:
        for output_root in get_saved_page_roots(Path(snapshot.output_dir), snapshot.url):
            return snapshot, output_root
    return None


def _original_request_url(domain: str, path: str = "", query_string: str = "") -> str:
    normalized_domain = (domain or "").split(":", 1)[0].lower()
    normalized_path = (path or "").lstrip("/")
    if normalized_path in ("", "index.html"):
        normalized_path = ""
    target = f"https://{normalized_domain}"
    if normalized_path:
        target = f"{target}/{normalized_path}"
    if query_string:
        target = f"{target}?{query_string}"
    return target


def _serve_output_path(request, snapshot_root: Path, output_root: Path, rel_path: str, show_indexes: bool):
    # A provider's URL aliases may point to sibling outputs in the same snapshot.
    # Containment and authorization use the complete snapshot as their boundary.
    response_prefix = output_root.relative_to(snapshot_root)
    candidates: list[str] = []
    rel_path = rel_path or ""
    if rel_path.endswith("/"):
        rel_path = f"{rel_path}index.html"
    for path in _url_alias_paths(request, rel_path):
        if "." not in Path(path).name:
            candidates.append(f"{path.rstrip('/')}/index.html")
        candidates.append(path)

    for candidate in candidates:
        try:
            return serve_static_with_byterange_support(
                request,
                str(response_prefix / candidate),
                document_root=str(snapshot_root),
                show_indexes=show_indexes,
                is_snapshot_file=True,
            )
        except Http404:
            pass

    if rel_path.endswith("index.html"):
        rel_dir = rel_path[: -len("index.html")]
        try:
            return serve_static_with_byterange_support(
                request,
                str(response_prefix / rel_dir),
                document_root=str(snapshot_root),
                show_indexes=True,
                is_snapshot_file=True,
            )
        except Http404:
            return None
    return None


def _build_snapshot_response(request: HttpRequest, snapshot: Snapshot, path: str = ""):
    rel_path = path or ""
    with measure_snapshot_io(request, "snapshot_request_config", storage=False):
        request_config = get_request_config(
            request,
            resolve_plugins=rel_path.startswith("_static/") or rel_path == "_static",
        )
    setattr(request, "archivebox_config", request_config)
    setattr(request, "archivebox_snapshot_url", snapshot.url)
    setattr(request, "archivebox_snapshot", snapshot)
    setattr(request, "archivebox_cache_policy", "public" if snapshot.permissions == PERMISSIONS_PUBLIC else "private")
    snapshot._runtime_config = request_config

    if request.__dict__.get("archivebox_crawler_raw"):
        # Host authorization has already selected this snapshot. A declared
        # crawler output needs only its saved file, never manifests or fallbacks.
        setattr(request, "archivebox_output_revision", "")
        for root in dict.fromkeys(snapshot.storage_path_candidates()):
            try:
                response = serve_static_with_byterange_support(request, rel_path, document_root=root, is_snapshot_file=True)
            except Http404:
                continue
            return add_memento_headers(request, snapshot, response, path=rel_path, enclosures=False)
        raise Http404

    if rel_path.startswith("_static/") or rel_path == "_static":
        from archivebox.core.installed_static_assets import INSTALLED_STATIC_ASSET, represents_installed_static_asset

        installed = getattr(request, "scope", {}).get(INSTALLED_STATIC_ASSET)
        if installed is not None and installed.name != rel_path:
            raise Http404
        response = (
            installed.metadata_response() if installed is not None else serve_plugin_static_asset(rel_path, request_config, HttpResponse)
        )
        if response is not None and represents_installed_static_asset(request):
            patch_vary_headers(response, ("Accept-Encoding",))
        if response is not None:
            if response.get("Content-Type", "").startswith("text/html"):
                from archivebox.plugins.discovery import add_document_metadata

                response.content = add_document_metadata(response.content.decode(response.charset), snapshot.url)
                return add_memento_headers(request, snapshot, response, primary=False)
            if request.method in {"GET", "HEAD"} and (etag := response.get("ETag")):
                conditional = get_conditional_response(request, etag=etag, response=response)
                if conditional is not None and conditional.status_code == 304:
                    # Django retains ordinary cache validators, but plugin
                    # assets also need their worker scope and security headers.
                    # Authorization above still runs before any revalidation.
                    for name, value in response.items():
                        if name.lower() not in {"content-type", "content-length"}:
                            conditional[name] = value
                if conditional is not response:
                    return conditional
            return installed.stream_response(response) if installed is not None and request.method == "GET" else response

    if rel_path == "progress.json":
        # Host routing forwards every snap-* path to SnapshotHostView, so we forward
        # /progress.json on through to the same view used everywhere else. The caller
        # passes snapshot_id explicitly in the query string — we don't read it from the
        # subdomain (this keeps the endpoint identical across all security modes).
        # Same <100 ms DB/cache-only contract as the admin progress route.
        # Dispatch before any snapshot file resolution, stat, or storage access.
        return live_progress_view(request, authorized_snapshot=snapshot)

    if rel_path.startswith("_card/"):
        # SnapshotHostView/SnapshotFileView have already authorized this
        # snapshot. Look up the result through its relation so a card ID from
        # another isolated snapshot can never render here.
        return _plugin_card_document_response(request, snapshot, rel_path.removeprefix("_card/"))

    is_directory_request = bool(path) and path.endswith("/")
    show_indexes = bool(request.GET.get("files")) or (request_config.USES_SUBDOMAIN_ROUTING and is_directory_request)
    if not show_indexes and (not rel_path or rel_path == "index.html"):
        if request_config.CONTROL_PLANE_ENABLED and snapshot.permissions in (PERMISSIONS_PUBLIC, PERMISSIONS_UNLISTED):
            # Snapshot detail is trusted application UI and belongs on web.*.
            # snap-* is for isolated saved outputs and plugin frames. Keep the
            # private snapshot cookie path below: its grant is host-only and must
            # never be mistaken for an admin session on web.*.
            target = build_snapshot_detail_url(snapshot, request=request, config=request_config)
            if request.META.get("QUERY_STRING"):
                target = f"{target}?{request.META['QUERY_STRING']}"
            return add_memento_headers(request, snapshot, redirect(target))
        return SnapshotView.render_live_index(request, snapshot)

    if not rel_path or rel_path.endswith("/"):
        if show_indexes:
            rel_path = rel_path.rstrip("/")
        else:
            rel_path = f"{rel_path}index.html"
    rel_path = _safe_archive_relpath(rel_path)
    if rel_path is None:
        raise Http404

    # Raw source previews and thumbnails are rendered by the file server.
    # Only plugin templates can need metadata for other files in the capture.
    plugin_preview_requested = (
        request.GET.get("preview") not in (None, "", "thumbnail", "options")
        and not request.GET.get("raw")
        and not request.GET.get("files")
        and not request.META.get("HTTP_RANGE")
        # A saved PDF with an ArchiveResult must use the same download
        # page as a standalone PDF instead of embedding a native viewer.
        and not (request_config.SHOULD_NEUTER_RISKY_REPLAY and rel_path.lower().endswith(".pdf"))
    )
    with measure_snapshot_io(request, "snapshot_result_metadata", storage=False):
        rel_path, archive_result, fallback_relpaths = _resolve_archiveresult_relpath(
            snapshot,
            rel_path,
            include_all_files=plugin_preview_requested,
        )
        # The completed hashes result is the seal marker. Its DB revision avoids
        # stat/read of hashes.json on every static asset and WACZ range request.
        hashes_result = (
            snapshot.archiveresult_set.filter(plugin="hashes", status="succeeded")
            .order_by("-modified_at", "-pk")
            .values("id", "modified_at", "output_files")
            .first()
        )
    hashes_files = hashes_result["output_files"] if hashes_result else None
    has_hashes = isinstance(hashes_files, dict) and any(
        isinstance(hashes_files.get(path), dict) for path in ("hashes.json", "hashes/hashes.json")
    )
    revision = f"{hashes_result['id'].hex}-{hashes_result['modified_at'].isoformat()}" if has_hashes and hashes_result else ""
    if revision and hashes_result and archive_result and archive_result.modified_at > hashes_result["modified_at"]:
        # A hook can republish this asset after hashing. Invalidate its ETag
        # without expiring unrelated files or reading their bytes when serving the file.
        revision += f"-{archive_result.pk.hex}-{archive_result.modified_at.isoformat()}"
    setattr(request, "archivebox_output_revision", revision)

    # Only declared documents from a successful capture can include a header.
    # Reuse the selected manifest instead of enumerating the entire snapshot.
    if archive_result and request.GET.get("previewer") and not request.GET.get("_abx_thumbnail"):
        filename = rel_path.removeprefix(f"{archive_result.plugin}/")
        outputs = getattr(plugin_modules("cards").get(archive_result.plugin), "article_outputs", ())
        if filename in outputs and archive_result.output_file_path(filename) == rel_path:
            setattr(request, "archivebox_article_outputs", [rel_path])

    if archive_result and request.GET.get("preview") == "options":
        files = archive_result.output_file_map()
        info = files.get(rel_path) or files.get(rel_path.removeprefix(f"{archive_result.plugin}/")) or {}
        setattr(request, "archivebox_file_mimetype", info.get("mimetype"))

    plugin_preview = _plugin_full_preview_response(request, snapshot, rel_path, archive_result) if plugin_preview_requested else None
    # All snapshot pages identify their source; only the primary representation is a Memento.
    if plugin_preview is not None:
        return add_memento_headers(
            request,
            snapshot,
            plugin_preview,
            path=rel_path,
            primary=bool(archive_result and rel_path == archive_result.embed_path()),
        )

    # The requested output establishes which legacy layout is present. Probing
    # directory existence first doubles remote lookups and can still race with
    # migration or deletion before the file is opened.
    # Pre-0.9 snapshots already use the timestamp directory as their primary
    # path. Retrying that identical candidate would repeat remote case folding.
    roots = dict.fromkeys(snapshot.storage_path_candidates())
    for snapshot_root in roots:
        for candidate_path in dict.fromkeys(name for path in (rel_path, *fallback_relpaths) for name in _url_alias_paths(request, path)):
            try:
                file_started = time.perf_counter()
                response = serve_static_with_byterange_support(
                    request,
                    candidate_path,
                    document_root=snapshot_root,
                    show_indexes=show_indexes,
                    is_snapshot_file=True,
                )
                response["Server-Timing"] = f"snapshot_file;dur={(time.perf_counter() - file_started) * 1000:.1f}"
                return add_memento_headers(
                    request,
                    snapshot,
                    response,
                    path=candidate_path,
                    primary=bool(archive_result and candidate_path == archive_result.embed_path()),
                )
            except Http404:
                continue

        # A missing file doesn't imply a missing snapshot. Only fall back to
        # older layouts if this layout is absent, as for Snapshot.output_dir.
        # Probe after a miss so a normal request only opens the file once.
        with measure_snapshot_io(request, "output_root_lookup") as operation:
            if hasattr(os, "O_PATH"):
                found = _resolve_existing_path(snapshot_root, request=request, operation=operation)
            else:
                found = snapshot_root.resolve() if snapshot_root.is_dir() else None
        if found is not None:
            _validate_archive_root(request, snapshot_root, found)
            break
    else:
        raise Http404

    if not (show_indexes or request.GET.get("raw")):
        for module in plugin_modules("documents").values():
            lookup = getattr(module, "saved_resource_path", None)
            if lookup is None:
                continue
            with measure_snapshot_io(request, "snapshot_asset_lookup"):
                asset = lookup(found, rel_path)
            if asset and asset != rel_path:
                response = serve_static_with_byterange_support(
                    request,
                    asset,
                    document_root=snapshot_root,
                    is_snapshot_file=True,
                )
                return add_memento_headers(request, snapshot, response, path=asset, primary=False)

    # Original URL fallbacks apply to /assets/main.js. A provider-qualified
    # /wget/cdn.example.org/main.js already names its archive location.
    saved_page_roots = tuple(get_saved_page_roots(snapshot_root, snapshot.url, check_exists=False))
    prefix = rel_path.partition("/")[0]
    if any(root.relative_to(snapshot_root).parts[0] == prefix for root in saved_page_roots):
        raise Http404
    for output_root in saved_page_roots:
        response = _serve_output_path(request, snapshot_root, output_root, rel_path, show_indexes)
        if response is not None:
            return response

    raise Http404


def _serve_snapshot(request: HttpRequest, snapshot: Snapshot, path: str = ""):
    from archivebox.misc.file_lookup import FileLookupCancelled

    from archivebox.core.snapshot_timing import SNAPSHOT_PREHEADER_DEADLINE

    # A snapshot host can also serve login and API requests. Only start
    # the storage deadline once the view has authorized this snapshot.
    if arm := getattr(request, "scope", {}).get(SNAPSHOT_PREHEADER_DEADLINE):
        arm()
    setattr(request, "archivebox_snapshot_preheader_deadline", True)
    mark_snapshot_phase(request, "snapshot_entry")
    started, cpu_started = time.perf_counter(), time.thread_time()
    try:
        response = _build_snapshot_response(request, snapshot, path)
        if response is None:
            raise Http404
    except FileLookupCancelled:
        return HttpResponse(status=504, headers={"Cache-Control": "no-store"})
    mark_snapshot_phase(request, "snapshot_built")
    # Response construction only, not body streaming or time queued before the
    # view. Thread CPU excludes other capture workers; wall time includes waits.
    timings = f"snapshot;dur={(time.perf_counter() - started) * 1000:.1f}, snapshot_cpu;dur={(time.thread_time() - cpu_started) * 1000:.1f}"
    response["Server-Timing"] = ", ".join(filter(None, (response.get("Server-Timing"), timings)))
    if response.status_code in (200, 206, 304) and response.get("Cache-Control") == FAVICON_CACHE_CONTROL:
        return response
    if path != "progress.json" and response.status_code in (200, 206, 304):
        if not response.get("Cache-Control"):
            policy = "public" if snapshot.permissions == PERMISSIONS_PUBLIC else "private"
            response.headers["Cache-Control"] = f"{policy}, max-age=60, stale-while-revalidate=300"
        if snapshot.permissions != PERMISSIONS_PUBLIC or request.__dict__.get("archivebox_original_authorized"):
            patch_cache_control(response, private=True)
    else:
        response.headers["Cache-Control"] = "private, no-store"
    patch_vary_headers(response, ("Cookie", "Authorization"))
    return response


def _serve_original_domain(request: HttpRequest, domain: str, path: str = ""):
    request_config = get_request_config(request, resolve_plugins=False)
    setattr(request, "archivebox_config", request_config)
    domain = domain.split(":", 1)[0].lower()
    if domain in {"admin", "web", "api"} or is_snapshot_subdomain(domain):
        raise Http404
    if path == "_archivebox/auth":
        snapshot = _find_snapshot_by_ref(str(request.GET.get("snapshot") or ""), request=request)
        try:
            payload = signing.loads(str(request.GET.get("grant") or ""), salt=SNAPSHOT_GRANT_SALT, max_age=SNAPSHOT_GRANT_MAX_AGE)
        except signing.BadSignature:
            raise Http404
        if (
            not snapshot
            or urlsplit(snapshot.url).hostname != domain
            or not isinstance(payload, dict)
            or payload.get("original_domain") != domain
        ):
            raise Http404
        return _snapshot_auth_response(request, snapshot)

    requested_root_index = path in ("", "index.html") or path.endswith("/")
    rel_path = path or ""
    if not rel_path or rel_path.endswith("/"):
        rel_path = f"{rel_path}index.html"
    rel_path = _safe_archive_relpath(rel_path)
    if rel_path is None:
        raise Http404

    parts = path.split("/", 3) if path.startswith("_archivebox/files/") else None
    snapshot_id = None
    if parts:
        if len(parts) != 4:
            raise Http404
        try:
            snapshot_id = UUID(parts[2])
        except ValueError as error:
            raise Http404 from error
    if parts and request.GET.get("raw") and not request.GET.get("preview"):
        # An exact raw file never rewrites document links. Authorize only the
        # named snapshot instead of hydrating all captures of its original host.
        snapshots = _visible_snapshots_for_domain(request, domain, snapshot_id=snapshot_id, raw=True)
        if not snapshots or str(snapshots[0].id) != parts[2]:
            raise Http404
        setattr(request, "archivebox_original_domain", domain)
        return _serve_snapshot(request, snapshots[0], parts[3])

    snapshots = _visible_snapshots_for_domain(request, domain, snapshot_id=snapshot_id)
    original_links = {
        urlsplit(snapshot.url)._replace(scheme="", fragment="").geturl(): build_original_url(
            domain,
            (urlsplit(snapshot.url).path or "/") + (f"?{urlsplit(snapshot.url).query}" if urlsplit(snapshot.url).query else ""),
            request=request,
        )
        for snapshot in reversed(snapshots)
        if snapshot.output_size > 0
    }
    setattr(request, "archivebox_original_links", original_links)
    setattr(request, "archivebox_original_domain", domain)
    if parts:
        snapshot = next((item for item in snapshots if str(item.id) == parts[2]), None)
        if not snapshot:
            raise Http404
        return _serve_snapshot(request, snapshot, parts[3])

    query = request.META.get("QUERY_STRING", "")
    if query == "raw=1":
        query = ""
    exact = [item for item in snapshots if (urlsplit(item.url).path or "/") == f"/{path}" and urlsplit(item.url).query == query]
    match = None
    for snapshot in exact:
        results = list(snapshot.archiveresult_set.filter(status=ArchiveResult.StatusChoices.SUCCEEDED))
        for output_path in get_snapshot_canonical_html(snapshot, results):
            try:
                return _serve_snapshot(request, snapshot, output_path)
            except Http404:
                continue

        # A newer capture can have the saved response on disk without an
        # ArchiveResult. Check it before taking an older canonical document.
        match = _latest_file_match(request, [snapshot], domain, rel_path)
        if match:
            break

    # A response captured for /item?id=1 must never stand in for /item?id=2.
    # Snapshot URL selection above retains the original query verbatim.
    if query:
        if not exact:
            raise Http404
        snapshots = exact

    if not match:
        match = _latest_file_match(request, snapshots, domain, rel_path)
    if not match and "." not in Path(rel_path).name:
        index_path = f"{rel_path.rstrip('/')}/index.html"
        match = _latest_file_match(request, snapshots, domain, index_path)
    if not match and "." not in Path(rel_path).name:
        html_path = f"{rel_path}.html"
        match = _latest_file_match(request, snapshots, domain, html_path)

    root_match = (match[0], match[1]) if match else _latest_output_root(snapshots, domain)
    output_root = root_match[1] if root_match else None
    if root_match:
        setattr(request, "archivebox_cache_policy", "public" if root_match[0].permissions == PERMISSIONS_PUBLIC else "private")
    if request_config.USES_SUBDOMAIN_ROUTING and request.path.startswith("/original/"):
        snapshot = root_match[0] if root_match else (snapshots[0] if requested_root_index and snapshots else None)
        if snapshot:
            snapshot_path = (match[1].relative_to(Path(snapshot.output_dir)) / match[2]).as_posix() if match else path
            target = build_snapshot_url(str(snapshot.id), snapshot_path, request=request, config=request_config)
            if request.META.get("QUERY_STRING"):
                target = f"{target}?{request.META['QUERY_STRING']}"
            return add_memento_headers(request, snapshot, redirect(target))
    show_indexes = bool(request.GET.get("files"))
    if match:
        snapshot, output_root, rel_to_root = match
        setattr(request, "archivebox_snapshot_url", snapshot.url)
        setattr(request, "archivebox_snapshot", snapshot)
        response = _serve_output_path(request, Path(snapshot.output_dir), output_root, str(rel_to_root), show_indexes)
        if response is not None:
            return add_memento_headers(request, snapshot, response, path=str(rel_to_root), primary=False)

    if root_match:
        setattr(request, "archivebox_snapshot_url", root_match[0].url)
        setattr(request, "archivebox_snapshot", root_match[0])
        response = _serve_output_path(request, Path(root_match[0].output_dir), root_match[1], rel_path, show_indexes)
        if response is not None:
            return add_memento_headers(request, root_match[0], response, path=rel_path, primary=False)

    if requested_root_index and not show_indexes:
        if snapshots:
            return SnapshotView.render_live_index(request, snapshots[0])

    if request_config.PUBLIC_ADD_VIEW or can_add_crawl(request):
        target_url = _original_request_url(domain, path, request.META.get("QUERY_STRING", ""))
        return redirect(build_web_url(f"/web/{quote(target_url, safe=':/')}"))

    raise Http404


class SnapshotHostView(View):
    """Serve snapshot directory contents on <snapshot-subdomain>.<listen_host>/<path>."""

    def get(self, request, snapshot_id: str, path: str = ""):
        if path not in {"_auth", "progress.json"}:
            mark_snapshot_phase(request, "snapshot_route")
        request_config = get_request_config(request)
        batch = getattr(request, "scope", {}).get("archivebox.card_batch")
        if batch is not None and "snapshot" in batch:
            snapshot = deepcopy(batch["snapshot"])
        else:
            snapshot = _find_snapshot_by_ref(snapshot_id, request=request, card=path.startswith("_card/"))

        if not snapshot:
            raise Http404
        if path == "_auth":
            return _snapshot_auth_response(request, snapshot)
        if not can_view_snapshot(request, snapshot) and not _has_snapshot_cookie(request, snapshot):
            return _private_snapshot_auth_redirect(request, snapshot, path)

        canonical_host = get_snapshot_host(str(snapshot.id), config=request_config)
        if not host_matches(request.get_host(), canonical_host):
            target = build_snapshot_url(str(snapshot.id), path, request=request, config=request_config)
            if request.META.get("QUERY_STRING"):
                target = f"{target}?{request.META['QUERY_STRING']}"
            return add_memento_headers(request, snapshot, redirect(target))

        # Store only the narrow public projection, before attaching any
        # request-specific config. Each card still checks access and ownership.
        if (
            batch is not None
            and "snapshot" not in batch
            and snapshot.permissions == PERMISSIONS_PUBLIC
            and not request_config.REVERSE_PROXY_WHITELIST
        ):
            batch["snapshot"] = deepcopy(snapshot)
        return _serve_snapshot(request, snapshot, path)


class SnapshotFileView(View):
    """Serve snapshot directory contents on a single-domain path."""

    def get(self, request, snapshot_id: str, path: str = ""):
        if path not in {"_auth", "progress.json"}:
            mark_snapshot_phase(request, "snapshot_route")
        snapshot = _find_snapshot_by_ref(snapshot_id, request=request)
        if not snapshot:
            raise Http404
        if path == "_auth":
            return _snapshot_auth_response(request, snapshot)
        if not can_view_snapshot(request, snapshot) and not _has_snapshot_cookie(request, snapshot):
            return _private_snapshot_auth_redirect(request, snapshot, path)

        return _serve_snapshot(request, snapshot, path)


class OriginalDomainHostView(View):
    """Serve responses from the most recent snapshot when using <domain>.<listen_host>/<path>."""

    def get(self, request, domain: str, path: str = ""):
        return _serve_original_domain(request, domain, path)


class OriginalDomainView(View):
    """Serve saved files by original domain on a single-domain path."""

    def get(self, request, domain: str, path: str = ""):
        return _serve_original_domain(request, domain, path)


class PublicIndexView(ListView):
    """Keep browsing responsive while the same small server is archiving.

    Performance takes priority over perfect initial totals: on a 1 vCPU / 1 GB
    host with hundreds of thousands of snapshots, even an indexed count can
    consume the entire roughly 0.5-0.7 second page-load budget. Benchmark with
    the runner active, since it shares the CPU, memory, and SQLite database.

    The unfiltered list therefore renders rows first and accepts missing/stale
    display totals. A later ordinary reload can show the background-cached
    count; do not restore a synchronous COUNT or add polling just to fill it in.

    NEVER add new composite indexes when existing indexes can be combined or
    queried smartly to get reasonable performance. Exact totals are not always
    needed for correct browsing: lookahead determines whether another page
    exists, while visibility and row ordering must remain exact.
    """

    template_name = "public_index.html"
    model = Snapshot
    paginator_class = AcceleratedPaginator
    public_search_uses_sql = False
    search_fragment = None

    def get_template_names(self):
        templates = super().get_template_names()
        if self.search_fragment:
            # Themes can opt into the same fragment; a full custom template
            # still works with the browser's existing DOM region selectors.
            return [f"{self.template_name}#search-results", *templates]
        return templates

    def pagination_context(self, page, count):
        def page_url(number):
            params = self.request.GET.copy()
            params[self.page_kwarg] = str(number)
            return "?" + params.urlencode()

        # The page's paginator counts only the rows seen by the lookahead.
        # Numbered links require an independent, permission-scoped total.
        display = AcceleratedPaginator(range(count), page.paginator.per_page) if count is not None else None
        return {
            "opts": Snapshot._meta,
            "page_num": page.number,
            "display_num_pages": display.num_pages if display else None,
            "display_page_links": display.page_links(page.number, page_url) if display else [],
            "previous_page_url": page_url(page.previous_page_number()) if page.has_previous() else None,
            "next_page_url": page_url(page.next_page_number()) if page.has_next() else None,
            "display_result_count": count if count is not None else page.end_index(),
            "result_count_exact": count is not None,
        }

    def get_paginate_by(self, queryset):
        runtime_config = self.__dict__.get("runtime_config")
        if runtime_config is None:
            self.runtime_config = runtime_config = get_request_config(self.request, resolve_plugins=False)
        return runtime_config.SNAPSHOTS_PER_PAGE

    def _base_public_snapshot_fields(self) -> tuple[str, ...]:
        return (
            "id",
            "created_at",
            "modified_at",
            "url",
            "timestamp",
            "bookmarked_at",
            "title",
            "downloaded_at",
            "status",
            "output_size",
            "permissions",
            # Modern snapshot URLs need the filesystem version and owner's name.
            # Deferring these caused four extra SELECTs per displayed snapshot.
            "fs_version",
            "crawl__created_by__username",
        )

    def _ordered_public_page_from_order_index(self, *, page_number: int, page_size: int) -> list[Snapshot]:
        # Read IDs before hydrating rows, preserving stable timestamp ties and
        # avoiding related-object/large-field loads for skipped snapshots.
        start = (page_number - 1) * page_size
        if self.folder_query is None:
            snapshots = Snapshot.objects.exclude(status=Snapshot.DELETING_STATE)
            if connection.vendor == "sqlite":
                # A direct permissions equality can make SQLite scan that
                # low-cardinality index and sort every public snapshot before
                # LIMIT. CASE keeps the exact visibility predicate while letting
                # it walk the existing chronological index and sort only ties.
                snapshots = snapshots.filter(Case(When(permissions=PERMISSIONS_PUBLIC, then=True), default=False))
            else:
                snapshots = snapshots.filter(permissions=PERMISSIONS_PUBLIC)
            # The default ordering already ends with -pk. Appending id again
            # in the opposite direction defeats SQLite's ordered index walk.
            page_ids = list(
                snapshots.order_by(*(self.ordering or ())).values_list("id", flat=True)[start : start + page_size + 1],
            )
        else:
            # Folder/smart-folder predicates can prefer their own indexes or
            # custom ordering. Keep the bounded probe and fallback for them.
            page_ids = queryset_page(
                public_snapshots_queryset(Snapshot.objects.filter(self.folder_query))
                .order_by(*(self.ordering or ()), "id")
                .values_list("id", flat=True),
                base_queryset=Snapshot.objects.values_list("id", flat=True),
                start=start,
                size=page_size + 1,
            )
        return list(
            public_snapshots_queryset(Snapshot.objects.filter(pk__in=page_ids))
            .select_related("crawl__created_by")
            .order_by(*(self.ordering or ()), "id")
            .only(*self._base_public_snapshot_fields()),
        )

    def paginate_queryset(self, queryset, page_size):
        queryset = cast(SnapshotQuerySet, queryset)
        query = self.request.GET.get("q", default="").strip()
        page_number = self.kwargs.get(self.page_kwarg) or self.request.GET.get(self.page_kwarg) or 1
        state = self.__dict__.get("public_search_state")
        if query:
            mode = get_search_mode(self.request.GET.get("search_mode") or "query", config=getattr(self.request, "archivebox_config"))
            direct = mode == "url" or self.public_search_uses_sql
            if not direct and (state is None or not state.get("done")):
                # An in-flight search cannot validate a later page. Keep the
                # bookmarked URL until the final fragment restores its offset.
                if str(page_number).isdigit() and int(page_number) > 1:
                    page_number = 1
            if page_number == "last":
                # Only this explicit request needs the total before slicing.
                total = queryset_page_count(queryset)
                if total is None:
                    raise InvalidPage("Last page unavailable")
                page_number = max(1, (total + page_size - 1) // page_size)

        try:
            page_number = int(page_number)
            if page_number < 1:
                raise ValueError("Page must be positive")
        except (ValueError, TypeError) as err:
            raise Http404(f"Invalid page ({page_number}): {err}") from err

        start = (page_number - 1) * page_size
        preview = self.search_fragment == "preview" and not start
        limit = 2 if preview else page_size + 1
        page_ids = streamed_page_ids(self.request) if query else None
        hydration = queryset
        if (sql_page := getattr(self.request, "_archivebox_sql_page", None)) is not None and not self.selected_folder:
            page_ids = [UUID(pk) for pk in sql_page[:limit]]
        elif state is not None and hasattr(self, "public_rank_scope"):
            # Intersect provider IDs only up to the first visible lookahead.
            # Counting the full cached membership would repeat the search
            # before the first row could be rendered.
            hydration = self.public_rank_scope
            page_ids = ranked_page_ids(hydration, state["ids"], start=start, size=limit, normalize=normalize_uuid)
        elif page_ids is None and self.public_search_uses_sql:
            # SQLite can otherwise sort every match before applying LIMIT.
            page_ids = queryset_page(
                queryset.values_list("pk", flat=True),
                base_queryset=Snapshot.objects.values_list("pk", flat=True),
                start=start,
                size=limit,
            )
        if page_ids is not None:
            snapshots = hydrate_page(hydration, page_ids[:limit], candidate_row=True)
        elif query or self.request.user.is_authenticated:
            snapshots = list(queryset[start : start + limit])
        else:
            snapshots = self._ordered_public_page_from_order_index(page_number=page_number, page_size=page_size)
        if not snapshots and page_number > 1:
            raise Http404(f"Invalid page ({page_number}): No snapshots")
        # Exhausting the rows gives an exact total for this read at no extra
        # cost. Otherwise the lookahead is only a lower bound: an absent count
        # is preferable to an on-request scan or a cached total smaller than
        # the rows we just observed. Cached overestimates are acceptable here.
        observed_count = start + len(snapshots)
        self.public_snapshot_count = observed_count
        if preview and len(snapshots) == limit:
            self.public_snapshot_count = None
        elif len(snapshots) > page_size:
            summary = (
                collection_summary(self.request.user, public=True)
                if not query and self.folder_query is None and not self.request.user.is_authenticated
                else None
            )
            cached_count = summary["snapshots"] if summary is not None else None
            self.public_snapshot_count = cached_count if cached_count is not None and cached_count >= observed_count else None

        # Give Django an in-memory lower bound, never the collection QuerySet
        # whose Paginator.count would issue COUNT(*). Navigation uses this read's
        # lookahead even when a stale total would hide a newly added page.
        # The template must use the separate display totals, not num_pages here.
        paginator = self.get_paginator(range(observed_count), page_size)
        page = paginator.page(page_number)
        page.object_list = snapshots[:page_size]
        return paginator, page, page.object_list, page.has_other_pages()

    def get_context_data(self, **kwargs):
        runtime_config = self.__dict__.get("runtime_config")
        if runtime_config is None:
            self.runtime_config = runtime_config = get_request_config(self.request, resolve_plugins=False)
        search_mode = get_search_mode(self.request.GET.get("search_mode") or "query", config=runtime_config)
        search_mode_backend = get_search_mode_backend(search_mode, config=runtime_config)
        query = self.request.GET.get("q", default="").strip()
        public_search_state = self.__dict__.get("public_search_state")
        uses_membership_cache = query and search_mode != "url" and not self.public_search_uses_sql
        public_search_pending = bool(
            uses_membership_cache and (public_search_state is None or not public_search_state.get("done")),
        )
        context = {
            **super().get_context_data(**kwargs),
            "VERSION": VERSION,
            "CONFIG": runtime_config,
            "COMMIT_HASH": runtime_config.COMMIT_HASH,
            "FOOTER_INFO": runtime_config.FOOTER_INFO,
            "WEB_BASE_URL": build_web_url(request=self.request, config=runtime_config),
            "search_mode": search_mode,
            "search_mode_options": get_search_mode_options(config=runtime_config),
            "public": True,
            "public_search_stream_pending": public_search_pending,
            # Tag/Domain sidebars and retained fragments do not need folder visibility checks.
            "folder_tree": self.folder_tree if settings.CUSTOM_TEMPLATES_ENABLED else SimpleLazyObject(lambda: self.folder_tree),
            "selected_folder": self.selected_folder,
            "folder_breadcrumbs": self.folder_breadcrumbs,
            "folder_readonly": True,
            "library_root_url": self.request.path,
            "snapshot_export_urls": build_snapshot_export_urls(
                self.request.GET,
                api=True,
                request=self.request,
            ),
        }
        from archivebox.core.sidebar import sidebar_context, sidebar_search_placeholder

        context["show_search_index_hint"] = bool(
            query
            and not public_search_pending
            and get_search_mode_base(search_mode, config=runtime_config) == "contents"
            and search_mode_backend
            and context["paginator"].count == 0,
        )
        context["public_snapshot_count"] = None if public_search_pending else self.public_snapshot_count
        count = context["public_snapshot_count"]
        pagination = self.pagination_context(context["page_obj"], count)
        context["public_page_count"] = pagination["display_num_pages"]
        context["search_fragment"] = self.search_fragment
        objects = context.get("object_list")
        self.preview_has_more = False
        if self.search_fragment == "preview":
            # Plugin icons and thumbnails are the expensive part of each row.
            # Hydrate enough to paint immediately; keep pagination and scope
            # intact for the full page that follows on the same URL.
            snapshots = list(objects[:2]) if objects is not None else []
            self.preview_has_more = len(snapshots) > 1
            snapshots = snapshots[:1]
        else:
            snapshots = list(objects or ())
        from archivebox.core.list_results_util import load_snapshot_list_results

        previous = self.request.headers.get("X-ArchiveBox-Search-Rows")
        if self.search_fragment and previous:
            self.retained_rows, self.row_cursor = search_row_cursor(snapshots, previous)
            context["search_retained"] = self.retained_rows
            snapshots = snapshots[self.retained_rows :]
        # Search replaces the table and footer. The live sidebar keeps its
        # own pagination and updates its links from the submitted URL.
        if not self.search_fragment or (settings.CUSTOM_TEMPLATES_ENABLED and not context.get("search_retained")):
            context.update(sidebar_context(self.request, public=True, folder_tree=context["folder_tree"]))
        if not self.search_fragment:
            context["search_placeholder"] = sidebar_search_placeholder(
                self.request,
                entries=context.get("sidebar_entries", ()),
                folder_tree=context["folder_tree"],
                public=True,
            )
        # Supply the same search form and stream with the public list's scope.
        # Only the admin changelist supplies actions, sort URLs and plugin operators.
        context["cl"] = {
            **pagination,
            "search_fields": True,
            "clear_all_filters_qs": self.request.path,
            "result_count": pagination["display_result_count"],
            "show_search_index_hint": context["show_search_index_hint"],
            "has_active_filters": self.folder_query is not None,
            "query": query,
            "params": self.request.GET,
            "filter_params": dict(self.request.GET.lists()),
            "search_mode": search_mode,
            "search_placeholder": context.get("search_placeholder"),
            "list_per_page": context["paginator"].per_page,
            "result_list": snapshots,
            "retained_rows": context.get("search_retained", 0),
            "search_stream_complete": not public_search_pending,
        }
        tag_names_by_snapshot: dict[str, list[str]] = {str(snapshot.id): [] for snapshot in snapshots}
        if snapshots:
            for snapshot_id, tag_name in (
                SnapshotTag.objects.filter(snapshot_id__in=tag_names_by_snapshot.keys())
                .order_by("tag__name")
                .values_list("snapshot_id", "tag__name")
                .iterator(chunk_size=1000)
            ):
                tag_names_by_snapshot[str(snapshot_id)].append(tag_name)

        # Icons, sizes, favicons, thumbnails and progress come from plain rows
        # plus the few manifest entries their links need (list_results_util).
        list_results = load_snapshot_list_results(snapshots)

        for snapshot in snapshots:
            summary = list_results[snapshot.id]
            snapshot._admin_output_results = summary.results
            counts = summary.status_counts
            snapshot.num_outputs_cached = counts["succeeded"]
            snapshot._admin_progress_stats = snapshot.get_progress_stats(counts=counts + summary.unnamed_status_counts)
            snapshot._public_tags = tag_names_by_snapshot[str(snapshot.id)]
            snapshot._tags_str_cached = ",".join(snapshot._public_tags)
            snapshot._snapshot_card_results = summary.results
            snapshot._snapshot_thumbnail_result = summary.thumbnail_result
            snapshot._is_archived_cached = bool(snapshot.downloaded_at or snapshot.status == Snapshot.StatusChoices.SEALED)
        context["object_list"] = snapshots
        if self.search_fragment and (hasattr(self, "public_rank_scope") or (public_search_state and not self.selected_folder)):
            # The provider appends IDs in discovery order. Once page one and
            # its lookahead exist, later hits only change the displayed count.
            # A Smart Folder's explicit ordering can still insert earlier rows.
            self.first_ranked_page_filled = (
                not self.preview_has_more and self.request.GET.get("page", "1") == "1" and context["page_obj"].has_next()
            )
        return context

    @cached_property
    def folder_tree(self):
        # A selected folder may depend on rules outside the visible tree.
        # Reuse the same Folder read for the compiler and the visible paths.
        return Folder.tree(public=True, request=self.request, folders=self._folder_rules.folders.values() if self.selected_folder else None)

    def get_queryset(self, **kwargs):
        from archivebox.core.admin_snapshots import SnapshotAdmin

        # Match ChangeList's descending primary-key tie break. A single add
        # can give every snapshot in the batch the same creation timestamp.
        self.ordering = [*(SnapshotAdmin.ordering or ()), "-pk"]
        self.selected_folder = self.request.GET.get("folder", "")
        self.folder_query = None
        self.folder_breadcrumbs = []
        folder_sort = False
        if self.selected_folder:
            from archivebox.core.smart_folders import RuleQuery

            self._folder_rules = RuleQuery(scope=discoverable_snapshots_queryset(self.request, Snapshot.objects.all()))
            by_id = {str(folder.pk): folder for folder in self.folder_tree}
            selected = by_id.get(self.selected_folder)
            if selected is None:
                raise Http404("Folder not found")
            self.folder_query = self._folder_rules.folder(selected.pk)
            folder_sort = selected.is_smart
            if folder_sort:
                setattr(self, "ordering", RuleQuery.ordering(selected))
            while selected:
                self.folder_breadcrumbs.insert(0, selected)
                selected = by_id.get(str(selected.parent_id))
        # Use the same predicate for ordinary pages and searched results.
        scope = Q()
        tag = self.request.GET.get("tag")
        if tag:
            scope &= Q(tags__id=int(tag)) if tag.isdecimal() else Q(pk__in=[])
        domain = self.request.GET.get("domain")
        if domain:
            try:
                scope &= Snapshot.objects.all().domain_q(domain)
            except ValueError:
                scope &= Q(pk__in=[])
        if tag or domain:
            self.folder_query = (self.folder_query if self.folder_query is not None else Q()) & scope
        qs = (
            discoverable_snapshots_queryset(self.request, super().get_queryset(**kwargs))
            .select_related("crawl__created_by")
            .only(*self._base_public_snapshot_fields())
        )
        if self.folder_query is not None:
            qs = qs.filter(self.folder_query)
        query = self.request.GET.get("q", default="").strip()

        if not query:
            return qs

        search_mode = get_search_mode(self.request.GET.get("search_mode") or "query", config=getattr(self.request, "archivebox_config"))
        if search_mode == "url":
            return qs.filter(url_search_q(query))
        cached_state = get_cached_search_state(self.request, public=True)
        self.public_search_state = cached_state
        settled = bool(cached_state and cached_state.get("done"))
        filtered = snapshot_search_queryset(
            qs,
            query,
            search_mode=search_mode,
            ranked=not folder_sort and "o" not in self.request.GET,
            settled=settled,
            public=True,
        )
        if filtered is not None:
            self.public_search_uses_sql = True
            return filtered.order_by(*(self.ordering or ()), "pk") if folder_sort else filtered
        if cached_state is not None:
            cached_ids = cached_state.get("ids") or []
            if not cached_ids:
                return qs.none()
            from django_abx_search.backends import filter_search_ids

            filtered = filter_search_ids(qs, cached_ids)
            if folder_sort:
                return filtered.order_by(*(self.ordering or ()))
            self.public_rank_scope = qs
            return filtered.order_by("pk")

        return qs.none()

    def get(self, *args, **kwargs):
        if can_view_snapshots(self.request):
            return redirect("/admin/core/snapshot/")
        if self.request.user.is_authenticated or get_request_config(self.request).PUBLIC_INDEX:
            phase = self.request.headers.get("X-ArchiveBox-Search-Fragment")
            if phase == "pagination":
                # Count only the public queryset. Never reuse an admin count or
                # hydrate rows and manifests again just to finish the footer.
                queryset = self.get_queryset()
                total = queryset_page_count(queryset)
                if total is None:
                    # The existing footer has working Previous / Next links.
                    return HttpResponse(status=204, headers={"Cache-Control": "private, no-store"})
                paginator = self.get_paginator(range(total), self.get_paginate_by(queryset))
                try:
                    page = paginator.page(self.request.GET.get(self.page_kwarg, 1))
                except InvalidPage as exc:
                    raise Http404 from exc
                response = render(
                    self.request,
                    "admin/change_list_panel.html#pagination",
                    {"public": True, "cl": self.pagination_context(page, total)},
                )
            else:
                self.search_fragment = phase if phase in {"preview", "rows"} and self.request.GET.get("q") else None
                try:
                    response = super().get(*args, **kwargs)
                except InvalidPage:
                    # "last" cannot be resolved from a lower bound.
                    return HttpResponse(status=503, headers={"Cache-Control": "private, no-store"})
            patch_vary_headers(
                response,
                ("X-ArchiveBox-Search-Fragment", "X-ArchiveBox-Search-Rows", "X-ArchiveBox-Search-Generation", "X-ArchiveBox-Search-Page"),
            )
            if self.request.user.is_authenticated:
                patch_cache_control(response, private=True, no_store=True)
            if hasattr(self, "row_cursor"):
                response["X-ArchiveBox-Search-Rows"] = self.row_cursor
                response["X-ArchiveBox-Search-Retained"] = str(self.retained_rows)
            if getattr(self, "preview_has_more", False):
                response["X-ArchiveBox-Search-More-Rows"] = "1"
            if self.search_fragment and (state := self.__dict__.get("public_search_state")) is not None:
                response["X-ArchiveBox-Search-Count"] = str(state.get("count", len(state["ids"])))
            if getattr(self, "first_ranked_page_filled", False):
                response["X-ArchiveBox-Search-Page-Filled"] = "1"
            return response
        else:
            return _admin_login_redirect_or_forbidden(self.request)


class AddView(UserPassesTestMixin, FormView):
    template_name = "add.html"
    form_class = AddLinkForm

    def _preferred_persona(self) -> str | None:
        saved_persona = self.request.COOKIES.get("archivebox_add_persona", "")
        name_limit = cast(Field, Persona._meta.get_field("name")).max_length
        # UTF-8 percent encoding can use twelve bytes per character.
        # AddLinkForm still resolves this hint through its visible queryset.
        if name_limit and 0 < len(saved_persona) <= name_limit * 12:
            try:
                saved_persona = unquote(saved_persona, errors="strict")
            except UnicodeDecodeError:
                saved_persona = ""
            if 0 < len(saved_persona) <= name_limit:
                return saved_persona
        return None

    def get_initial(self):
        """Prefill native capture fields when opening More options from another view."""
        initial = super().get_initial()
        if self.request.method in {"GET", "HEAD"}:
            if "persona" in self.request.GET:
                initial["persona"] = self.request.GET["persona"]
            elif saved_persona := self._preferred_persona():
                initial["persona"] = saved_persona
            url = self.request.GET.get("url", None)
            if url:
                initial["url"] = url if "://" in url else f"https://{url}"
            if "crawl_affinity" in self.request.GET:
                initial["crawl_affinity"] = self.request.GET["crawl_affinity"]
            if self._can_override_crawl_config():
                for field in (
                    "folder",
                    "tag",
                    "permissions",
                    "depth",
                    "max_urls",
                    "crawl_timeout",
                    "crawl_max_concurrent_snapshots",
                    "schedule",
                ):
                    if field in self.request.GET:
                        initial[field] = self.request.GET[field]
                if any(key.startswith("url_filters_") for key in self.request.GET):
                    initial["url_filters"] = (
                        self.get_form_class()
                        .base_fields["url_filters"]
                        .widget.value_from_datadict(
                            self.request.GET,
                            {},
                            "url_filters",
                        )
                    )

        return initial

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["request"] = self.request
        kwargs["defer_plugin_groups"] = self.request.method in {"GET", "HEAD"}
        return kwargs

    def test_func(self):
        return can_add_crawl(self.request)

    @timed_admin_view
    @method_decorator(never_cache)
    def get(self, request, *args, **kwargs):
        if "preview_affinity" in request.GET:
            from archivebox.crawls.affinity import preview

            try:
                matches = preview(request.GET["preview_affinity"].strip(), can_override=self._can_override_crawl_config())
                return JsonResponse({"matches": matches})
            except ValueError as error:
                return JsonResponse({"error": str(error)}, status=400)
        if "persona_config" not in request.GET:
            return super().get(request, *args, **kwargs)

        can_override = self._can_override_crawl_config()
        personas = Persona.objects.filter(name=request.GET["persona_config"])
        if not can_override:
            personas = personas.filter(permissions=PERMISSIONS_PUBLIC)
        persona = personas.first()
        if persona is None:
            response = JsonResponse({}, status=404)
        else:
            machine = getattr(request, "_archivebox_config_machine")
            config = get_config(persona=persona, resolve_plugins=can_override, machine=machine, include_machine=machine is not None)
            binary_urls = build_required_binary_url_lookup(discover_plugin_configs(), [config], machine=machine) if can_override else {}
            response = JsonResponse(self._persona_config_data(persona, config, binary_urls, can_override=can_override))
        return response

    def post(self, request: HttpRequest, *args: object, **kwargs: object):
        handler = self.preview_input if request.POST.get("preview") == "1" else super().post
        if "savepagenow" in request.POST:
            return self._save_page_now(request, request.POST["savepagenow"])
        return handler(request, *args, **kwargs)

    def _latest_snapshot_for_url(self, requested_url: str):
        return (
            discoverable_snapshots_queryset(
                self.request,
                SnapshotView.find_snapshots_for_url(requested_url),
            )
            .order_by("-bookmarked_at", "-created_at", "-timestamp")
            .first()
        )

    def _anonymous_persona(self) -> Persona | None:
        try:
            persona = Persona.find_named(get_request_config(self.request).ANONYMOUS_PERSONA)
        except ValidationError:
            return None
        return persona if persona and persona.permissions == PERMISSIONS_PUBLIC else None

    def _save_page_now(self, request, add_url, *, anonymous=False):
        try:
            add_url = validate_url(add_url)
        except ValueError:
            return HttpResponse(status=400)
        # A capture may have appeared between the navigation and form submission.
        if not anonymous and (snapshot := self._latest_snapshot_for_url(add_url)):
            return redirect(build_snapshot_detail_url(snapshot, request=request))
        # Automatic submissions can only use Anonymous. The Default Persona
        # needs its own submit button on the signed-in confirmation form.
        if not anonymous:
            choice = request.POST.get("save_as")
            confirmed = request.POST.get("confirmed") == "1"
            if choice == "anonymous":
                # DNS may have changed while the user was logging in.
                if not confirmed and not is_public_target(add_url):
                    return HttpResponseForbidden()
                anonymous = True
            elif choice != "default" or not confirmed:
                return HttpResponseForbidden()
        # A public save must resolve the configured public Persona exactly.
        # The interactive form's fallback to another profile is unsafe here.
        options = {"request": None if anonymous else request, "defer_plugin_groups": True}
        persona = None
        if anonymous:
            persona = self._anonymous_persona()
            if persona is None:
                return HttpResponseForbidden()
            name = persona.name
        else:
            # An explicit Default button must not silently use the last Persona
            # selected on /add/, whose preference cookie is scoped to that path.
            name = get_request_config(request).DEFAULT_PERSONA
        defaults_form = SavePageNowForm(initial={"persona": name}, **options)
        if defaults_form.default_persona is None or (anonymous and defaults_form.default_persona != persona):
            return HttpResponseForbidden()
        if not anonymous and defaults_form.default_persona.name.casefold() != name.casefold():
            return HttpResponseForbidden()
        # Save Page Now creates a Snapshot directly, bypassing the worker's
        # seed filter. Check Anonymous before persisting even the source URL.
        if anonymous:
            config = defaults_form.default_config
            if not Crawl.url_passes_compiled_filters(
                add_url,
                allowlist=split_filter_patterns(config.URL_ALLOWLIST),
                denylist=Crawl.effective_url_denylist(config),
            ):
                return HttpResponseForbidden()
        form_data = QueryDict(mutable=True)
        form_data["url"] = add_url
        form_data["persona"] = defaults_form.default_persona.name
        form_data["config"] = "{}"
        for field in (
            "depth",
            "max_urls",
            "crawl_max_size",
            "crawl_timeout",
            "timeout",
            "snapshot_max_size",
            "delete_after",
            "crawl_max_concurrent_snapshots",
            "permissions",
        ):
            form_data[field] = str(defaults_form.fields[field].initial or 0)
        if defaults_form.fields["start_paused"].initial:
            form_data["start_paused"] = "on"

        form = SavePageNowForm(data=form_data, **options)
        if not form.is_valid():
            return HttpResponse(status=400)
        if anonymous and form.cleaned_data["persona"] != persona:
            return HttpResponseForbidden()

        crawl = self._create_crawl_from_form(form, anonymous=anonymous)
        snapshot = Snapshot.from_json({"url": add_url, "tags": form.cleaned_data.get("tag", "")}, overrides={"crawl": crawl})
        assert snapshot is not None
        return redirect(build_snapshot_detail_url(snapshot, request=request))

    def preview_input(self, request, *args, **kwargs):
        from tempfile import TemporaryDirectory

        from archivebox.workers.runner import parse_crawl_input

        if workbook := request.FILES.get("workbook"):
            return self.preview_workbook(request, workbook)

        text = request.POST.get("url", "")
        if "url" not in request.POST and (source := request.FILES.get("url")):
            from io import TextIOWrapper

            from django.core.exceptions import RequestDataTooBig

            # Django counts multipart text fields, but not files. Apply the same
            # budget to the normalized text, including the existing form fields.
            limit = settings.DATA_UPLOAD_MAX_MEMORY_SIZE - len("url") - 2
            chunk_size = 64 * 1024
            for name, values in request.POST.lists():
                for value in values:
                    limit -= len(name) + 2
                    for offset in range(0, len(value), chunk_size):
                        limit -= len(value[offset : offset + chunk_size].encode())
            # UTF-8 decoding can only shrink the input by removing its BOM.
            if len(request.FILES.getlist("url")) != 1:
                return JsonResponse({}, status=400)
            if source.size > limit + 3:
                raise RequestDataTooBig("URL preview exceeded DATA_UPLOAD_MAX_MEMORY_SIZE.")

            # Match the textarea and multipart text's UTF-8 and newline handling.
            parts = []
            with TextIOWrapper(source.file, encoding="utf-8-sig", errors="replace", newline=None) as stream:
                while chunk := stream.read(chunk_size):
                    chunk = chunk.replace("\n", "\r\n")
                    limit -= len(chunk.encode())
                    if limit < 0:
                        raise RequestDataTooBig("URL preview exceeded DATA_UPLOAD_MAX_MEMORY_SIZE.")
                    parts.append(chunk)
            text = "".join(parts)

        if not text.strip():
            return JsonResponse({"format": None, "urls": []})

        # A preview posts only the input and parser choices. Use the Add
        # form's permission checks and the same frozen selection as a worker,
        # without creating a crawl or passing arbitrary settings to hooks.
        config = settings.CONFIG
        persona = None
        frozen = {}
        if "persona" in request.POST:
            from archivebox.config.common import build_crawl_config_snapshot
            from django_abx_plugins.selection import format_plugin_selection

            form = self.get_form()
            if "persona" in form.errors or "config" in form.errors:
                return JsonResponse({}, status=400)
            persona = form.cleaned_data["persona"]
            custom = self._get_custom_config_overrides(form)
            allowed = plugins.explicit_enabled_keys(custom) | {"PARSER"}
            choices = {key: value for key, value in custom.items() if key in allowed}
            if selected := form.cleaned_data.get("plugins"):
                choices["PLUGINS"] = format_plugin_selection(selected)
            try:
                frozen = build_crawl_config_snapshot(persona=persona, overrides=choices)
                config = get_config(crawl=Crawl(config=frozen, persona=persona), persona=persona)
            except ValueError:
                return JsonResponse({}, status=400)

        # Ask the hooks for one more URL than the Add form displays. Let
        # them stop on record boundaries, including multiline CSV fields.
        with TemporaryDirectory() as directory:
            snapshots = parse_crawl_input(
                text,
                Path(directory),
                config,
                parser_name=str(config.PARSER or "auto").strip().lower(),
                plugins=config.PLUGINS,
                persona=persona,
                overrides=frozen,
                limit=101,
            )
        input_format = next((fmt for item in snapshots if (fmt := getattr(item, "format", None))), None)
        urls = list(dict.fromkeys(item.url for item in snapshots))[:101]
        return JsonResponse({"format": input_format, "urls": urls})

    def preview_workbook(self, request, workbook):
        from tempfile import NamedTemporaryFile
        from xml.etree.ElementTree import ParseError
        from zipfile import BadZipFile

        from archivebox.misc.util import find_all_urls

        if not can_add_crawl(request):
            return HttpResponseForbidden()
        if Path(workbook.name).suffix.lower() != ".xlsx" or workbook.size > settings.DATA_UPLOAD_MAX_MEMORY_SIZE:
            return JsonResponse({}, status=400)

        for module in plugin_modules("document_sources").values():
            if ".xlsx" in getattr(module, "OFFICE_EXTENSIONS", ()):
                iter_document_content = module.iter_document_content
                break
        else:
            return JsonResponse({}, status=400)

        urls = {}
        try:
            # Use the same bounded parser as crawled workbooks so hyperlinks
            # attached to cell labels survive alongside URLs written as text.
            with NamedTemporaryFile(suffix=".xlsx") as source:
                for chunk in workbook.chunks():
                    source.write(chunk)
                source.flush()
                for kind, value in iter_document_content(Path(source.name)):
                    for url in (value,) if kind == "url" else find_all_urls(value):
                        try:
                            urls[validate_url(url)] = None
                        except ValueError:
                            continue
        except (BadZipFile, NotImplementedError, OSError, ParseError, RuntimeError, ValueError):
            return JsonResponse({}, status=400)
        return JsonResponse({"urls": list(urls)})

    def _can_override_crawl_config(self) -> bool:
        user = self.request.user
        return bool(user.is_authenticated and user.is_active and cast(User, user).is_superuser)

    def _get_custom_config_overrides(self, form: AddLinkForm) -> dict:
        custom_config = form.cleaned_data.get("config") or {}

        if not isinstance(custom_config, dict):
            return {}

        if not self._can_override_crawl_config():
            return {}

        return {
            str(key): value
            for key, value in custom_config.items()
            if not str(key).endswith("_BINARY") and str(key).upper() not in UI_MANAGED_CONFIG_KEYS
        }

    @staticmethod
    def _persona_config_data(persona, config, binary_urls, *, can_override):
        # Both the initial page and later selections expose the same fields.
        public_keys = {"CRAWL_AFFINITY", "CRAWL_MAX_CONCURRENT_SNAPSHOTS", "DELETE_AFTER", "ONLY_NEW", "PERMISSIONS", "TIMEOUT"}
        effective_config = redact_sensitive_config(config.model_dump(mode="json", include=None if can_override else public_keys))
        raw_config = {}
        config_binary_urls = {}
        if can_override:
            # The picker already reflects these Persona settings. Copying its
            # flags into the override editor can undo later picker changes.
            picker_flags = {plugin.enabled_key for _, _, plugins in AddLinkForm.get_plugin_groups() for plugin in plugins}
            excluded_keys = (
                host_config_keys()
                | UI_MANAGED_CONFIG_KEYS
                | {"DEFAULT_URL_DENYLIST", "CRAWL_AFFINITY"}
                | {name.upper() for key, names in plugins.enabled_input_names if key in picker_flags for name in names}
            )
            raw_config = redact_sensitive_config(
                {key: value for key, value in (persona.config or {}).items() if key.upper() not in excluded_keys},
            )
            config_binary_urls = get_plugin_config_binary_urls(config, binary_urls)
        return {"config": raw_config, "effective_config": effective_config, "binary_urls": config_binary_urls}

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        form = context["form"]
        request_config = get_request_config(self.request)
        required_search_plugin = f"search_backend_{request_config.SEARCH_BACKEND_ENGINE}".strip()
        can_override_crawl_config = self._can_override_crawl_config()
        resolve_on_selection = not form.is_bound and not settings.CUSTOM_TEMPLATES_ENABLED
        persona_field = form.fields["persona"]
        # The form has already applied visibility rules. Reuse these rows for
        # configuration, the select widget, and the recently created presets.
        personas = list(persona_field.queryset)
        persona_field.widget.choices = [(persona_field.prepare_value(p), persona_field.label_from_instance(p)) for p in personas]
        # Personas share this request's Machine row; resolving their overrides
        # must not re-fetch the same config once for every Persona in the menu.
        machine = getattr(self.request, "_archivebox_config_machine")
        # The stock form needs only the selected Persona before it can render.
        # Custom templates and validation errors still receive the full context.
        configured_personas = personas
        if resolve_on_selection:
            configured_personas = [persona for persona in personas if persona == form.default_persona]
        persona_configs = [
            (
                persona,
                form.default_config
                if persona == form.default_persona
                else get_config(
                    persona=persona,
                    resolve_plugins=can_override_crawl_config,
                    machine=machine,
                    include_machine=machine is not None,
                ),
            )
            for persona in configured_personas
        ]
        # Personas share the installed binaries; only their configured names and
        # paths differ. Resolve their union once, retaining per-persona choices.
        binary_url_lookup = (
            build_required_binary_url_lookup(
                discover_plugin_configs(),
                [form.default_config, *(config for persona, config in persona_configs if persona != form.default_persona)],
                machine=machine,
            )
            if can_override_crawl_config
            else {}
        )
        build_groups = can_override_crawl_config and self.request.method in {"GET", "HEAD"} and not form.is_bound
        persona_config_map = {
            persona.name: self._persona_config_data(persona, config, binary_url_lookup, can_override=can_override_crawl_config)
            for persona, config in persona_configs
        }
        if resolve_on_selection and configured_personas:
            selected = configured_personas[0].name
            if can_override_crawl_config:
                # Initialize the selected settings in HTML so the browser only
                # has to replace them when the selected Persona changes.
                form.initial["config"] = {
                    key: value for key, value in persona_config_map[selected]["config"].items() if value not in (None, "")
                }

        def prepare_plugin_groups():
            if build_groups:
                form.build_plugin_groups(form.default_config, binary_url_lookup=binary_url_lookup)
            if resolve_on_selection and configured_personas and can_override_crawl_config:
                for group in form.plugin_groups:
                    for card in group["plugins"]:
                        key = card["enabled_config_key"]
                        if key in form.default_config:
                            card["checked"] = bool(form.default_config[key])

        if build_groups and resolve_on_selection and self.request.method == "GET" and isinstance(self.request, ASGIRequest):
            # Only the built-in grid uses the plugin choices and cards during rendering.
            context["prepare_add_plugin_groups"] = prepare_plugin_groups
        else:
            prepare_plugin_groups()
        from archivebox.crawls.affinity import affinity_fields

        recent_personas = sorted(personas, key=operator.attrgetter("created_at"), reverse=True)[:5]
        return {
            **context,
            "title": "Create Crawl",
            # We can't just call request.build_absolute_uri in the template, because it would include query parameters
            "absolute_add_path": self.request.build_absolute_uri(self.request.path),
            "web_base_url": build_web_url("", request=self.request),
            "VERSION": VERSION,
            "FOOTER_INFO": request_config.FOOTER_INFO,
            "required_search_plugin": required_search_plugin,
            "persona_config_map": persona_config_map,
            "persona_config_data": {"common": {"effective_config": {}, "binary_urls": {}}, "personas": persona_config_map},
            "persona_config_lazy": resolve_on_selection,
            **(
                {"persona_config_map_json": json.dumps(persona_config_map, sort_keys=True, default=str)}
                if settings.CUSTOM_TEMPLATES_ENABLED
                else {}
            ),
            **affinity_fields(can_override=can_override_crawl_config),
            "recent_personas": recent_personas,
            "can_override_crawl_config": can_override_crawl_config,
            "stdout": "",
        }

    def _create_crawl_from_form(self, form, *, created_by_id=None, anonymous=False) -> Crawl:
        from archivebox.cli.archivebox_add import add, http_add_label
        from django_abx_plugins.selection import format_plugin_selection

        urls_input = form.cleaned_data["url"]
        urls = urls_input
        submitted_lines = [line.strip() for line in urls_input.splitlines() if line.strip()]
        if len(submitted_lines) == 1:
            try:
                # A lone URL pasted into /add/ is the same user-facing input as
                # `archivebox add https://...`: queue that URL directly so a
                # narrow plugin selection like `wget` can archive it without
                # also needing parser plugins. Multi-line or formatted text
                # remains verbatim import content for the internal parser root.
                urls = [validate_url(submitted_lines[0])]
            except ValueError:
                pass
        print(f"[+] Adding crawl input: {len(urls_input):,} characters")

        # Extract all form fields
        tag = form.cleaned_data["tag"]
        depth = int(form.cleaned_data["depth"])
        max_urls = int(form.cleaned_data.get("max_urls") or 0)
        crawl_max_size = int(form.cleaned_data.get("crawl_max_size") or 0)
        crawl_timeout = int(form.cleaned_data.get("crawl_timeout") or 0)
        timeout = form.cleaned_data.get("timeout")
        snapshot_max_size = int(form.cleaned_data.get("snapshot_max_size") or 0)
        delete_after = str(form.cleaned_data.get("delete_after") or "0").strip() or "0"
        crawl_max_concurrent_snapshots = int(form.cleaned_data["crawl_max_concurrent_snapshots"])
        permissions = str(form.cleaned_data.get("permissions") or "public").strip().lower()
        can_override_crawl_config = not anonymous and self._can_override_crawl_config()
        selected_plugins = form.cleaned_data.get("plugins", [])
        plugins = format_plugin_selection(selected_plugins) if can_override_crawl_config else ""
        schedule = form.cleaned_data.get("schedule", "").strip() if can_override_crawl_config else ""
        persona = form.cleaned_data.get("persona")
        start_paused = form.cleaned_data.get("start_paused", False) if can_override_crawl_config else False
        notes = form.cleaned_data.get("notes", "")
        url_filters = form.cleaned_data.get("url_filters") or {}
        plugin_config = form.cleaned_data.get("plugin_config") or {}
        if not isinstance(plugin_config, dict):
            plugin_config = {}
        if not can_override_crawl_config:
            plugin_config = {}
        custom_config = self._get_custom_config_overrides(form)
        custom_config.pop("DEFAULT_PERSONA", None)
        if persona:
            persona.ensure_dirs()

        if created_by_id is None:
            # Anonymous is a capture Persona. The signed-in staff user owns the job.
            created_by_id = self.request.user.pk

        config = {}
        effective_config = get_config(persona=persona) if persona else get_config()
        # The form posts its displayed default even when untouched. Carry
        # only changes across nodes, including an explicit automatic (zero).
        if crawl_max_concurrent_snapshots == int(effective_config.CRAWL_MAX_CONCURRENT_SNAPSHOTS):
            crawl_max_concurrent_snapshots = None
        if delete_after != str(effective_config.DELETE_AFTER):
            config["DELETE_AFTER"] = delete_after
        if timeout is not None and int(timeout) != int(effective_config.TIMEOUT):
            config["TIMEOUT"] = int(timeout)
        config.update(plugin_config)
        config.update(custom_config)
        if not anonymous and form.add_prefix("crawl_affinity") in form.data:
            affinity = form.cleaned_data["crawl_affinity"]
            if affinity != effective_config.CRAWL_AFFINITY:
                config["CRAWL_AFFINITY"] = affinity
        # The visible choice wins over defaults copied from a persona or preset.
        config["PERMISSIONS"] = permissions
        # Native multiline filter fields remain authoritative over their
        # single-line copies in the generic config editor.
        if can_override_crawl_config:
            for field, key in (("allowlist", "URL_ALLOWLIST"), ("denylist", "URL_DENYLIST")):
                if form.add_prefix(f"url_filters_{field}") in form.data:
                    config[key] = url_filters.get(field, "")
        # The checkbox is a submission choice. Workers freeze crawls without
        # the web server's environment, even when it matches the posted value.
        config["ONLY_NEW"] = bool(url_filters.get("only_new"))
        crawl, _snapshots = add(
            urls=urls,
            label=http_add_label(self.request.headers.get("Origin", ""), "Web UI Add Page"),
            depth=depth,
            max_urls=max_urls,
            crawl_max_size=crawl_max_size,
            crawl_timeout=crawl_timeout,
            snapshot_max_size=snapshot_max_size,
            crawl_max_concurrent_snapshots=crawl_max_concurrent_snapshots,
            tag=tag,
            url_allowlist=url_filters.get("allowlist") or "",
            url_denylist=url_filters.get("denylist") or "",
            plugins=plugins,
            persona=persona.name if persona else "Default",
            bg=True,
            created_by_id=created_by_id,
            folder_id=form.cleaned_data["folder"].pk if form.cleaned_data.get("folder") else None,
            config=config,
        )
        if notes:
            crawl.safe_update({"notes": sanitize_html_text(notes)}, refresh=False)
        if start_paused:
            crawl.pause()

        # 3. create a CrawlSchedule if schedule is provided
        if schedule:
            from archivebox.crawls.models import CrawlSchedule

            # Persist submitted policy, not crawl.config's frozen persona defaults.
            schedule_config = {
                key: value
                for key, value in {
                    "PLUGINS": plugins,
                    "CRAWL_MAX_URLS": max_urls,
                    "CRAWL_MAX_SIZE": crawl_max_size,
                    "CRAWL_TIMEOUT": crawl_timeout,
                    "SNAPSHOT_MAX_SIZE": snapshot_max_size,
                    "URL_ALLOWLIST": url_filters.get("allowlist"),
                    "URL_DENYLIST": url_filters.get("denylist"),
                }.items()
                if value
            }
            if crawl_max_concurrent_snapshots is not None:
                schedule_config["CRAWL_MAX_CONCURRENT_SNAPSHOTS"] = crawl_max_concurrent_snapshots
            crawl_schedule = CrawlSchedule.objects.create(
                template=crawl,
                schedule=schedule,
                is_enabled=True,
                config={**schedule_config, **config},
                label=crawl.label,
                notes=f"Auto-created from add page. {notes}".strip(),
                created_by_id=created_by_id,
            )
            crawl.schedule = crawl_schedule
            crawl.safe_update({"schedule": crawl_schedule}, refresh=False)

        return crawl

    def form_valid(self, form):
        try:
            crawl = self._create_crawl_from_form(form)
        except AllCapturePluginsDisabledError as error:
            form.add_error("config", str(error))
            return self.form_invalid(form)

        urls = form.cleaned_data["url"]
        schedule = form.cleaned_data.get("schedule", "").strip()
        rough_url_count = len([url for url in urls.splitlines() if url.strip()])

        schedule_msg = ""
        if schedule and crawl.schedule is not None:
            schedule_msg = format_html(" and <a href='{}'>scheduled to repeat {}</a>", crawl.schedule.admin_change_url, schedule)

        messages.success(
            self.request,
            format_html(
                "Created crawl with {} starting URL(s){}. Snapshots will be created and archived in the background. <a href='{}'>View Crawl →</a>",
                rough_url_count,
                schedule_msg,
                crawl.admin_change_url,
            ),
        )

        # Orchestrator (managed by supervisord) will pick up the queued crawl
        return redirect(crawl.admin_change_url)


class WebAddView(AddView):
    def _normalize_add_url(self, requested_url: str) -> str:
        if requested_url.startswith(("http://", "https://")):
            return requested_url
        return f"https://{requested_url}"

    def test_func(self):
        # Guests may see choices on the login host even on a private instance.
        # This view's POST only remembers a selection, it never creates a crawl.
        return super().test_func() or (
            not self.request.user.is_authenticated and host_matches(self.request.get_host().lower(), get_admin_host(request=self.request))
        )

    @method_decorator(csrf_protect)
    def post(self, request, *args, **kwargs):
        if request.user.is_authenticated or not host_matches(request.get_host().lower(), get_admin_host(request=request)):
            return HttpResponseForbidden()
        url = self._normalize_add_url(self._requested_url(request, kwargs, args))
        choice = request.POST.get("save_as")
        if choice not in {"default", "anonymous"} or (choice == "anonymous" and not self._anonymous_persona()):
            return HttpResponseForbidden()
        # Keep the choice out of the archived URL and bind it to this session
        # and destination. A link alone must never select automatic submission.
        request.session["savepagenow"] = {
            "url": url,
            "time": time.time(),
            "auto_submit": choice == "anonymous" and is_public_target(url),
        }
        next_url = quote(request.get_full_path(), safe="/:")
        return redirect(f"{build_admin_url('/admin/login/', request=request)}?next={next_url}")

    def _requested_url(self, request, kwargs, args) -> str:
        """The target URL of /web/<url>, including its own query string.

        Django has already percent-decoded the path once (/%C3%BCber -> /über);
        decoding again would turn a literal %20 in the target into a space. The
        query string arrives raw, so only its non-ASCII escapes are decoded,
        matching how the path is shown; %26 and friends must stay encoded.
        """
        url = str(kwargs.get("url") or (args[0] if args else ""))
        if url and (query := request.META.get("QUERY_STRING")):
            url = f"{url}?{uri_to_iri(query)}"
        return url

    def dispatch(self, request, *args, **kwargs):
        requested_url = self._requested_url(request, kwargs, args)
        if requested_url:
            snapshot = self._latest_snapshot_for_url(requested_url)
            if snapshot:
                return redirect(build_snapshot_detail_url(snapshot, request=request))
            # A miss enters Save Page Now, which may create a capture on GET.
            # Keep snapshot available but stop before offering or starting a save.
            if getattr(request, "migration_warning", ""):
                from archivebox.core.middleware import MigrationMiddleware

                return MigrationMiddleware.unavailable(request)

        request_host = (request.get_host() or "").lower()
        request_config = get_request_config(request)
        web_host = get_web_host(config=request_config, request=request)
        admin_host = get_admin_host(config=request_config, request=request)
        is_web_host = host_matches(request_host, web_host)
        is_admin_host = host_matches(request_host, admin_host)
        if is_web_host and not is_admin_host:
            return redirect(build_admin_url(request.get_full_path(), request=request))

        if not self.test_func():
            return HttpResponse(
                format_html(
                    (
                        "<center><br/><br/><br/>"
                        "No Snapshots match the given url: <code>{}</code><br/><br/><br/>"
                        'Return to the <a href="/" target="_top">Main Index</a>'
                        "</center>"
                    ),
                    requested_url or "",
                ),
                content_type="text/html",
                status=404,
            )

        return super().dispatch(request, *args, **kwargs)

    @method_decorator(never_cache)
    def get(self, request: HttpRequest, *args: object, **kwargs: object):
        requested_url = self._requested_url(request, kwargs, args)
        if not requested_url:
            raise Http404

        add_url = self._normalize_add_url(requested_url)
        if request.method == "HEAD":
            return HttpResponse()
        config = get_request_config(request)
        admin_host = get_admin_host(config=config, request=request)
        on_admin_host = host_matches(request.get_host().lower(), admin_host)
        public_target = is_public_target(add_url)
        if not on_admin_host:
            return redirect(build_admin_url(request.get_full_path(), request=request))

        signed_in = request.user.is_authenticated and on_admin_host
        # A login redirect looks same-origin. Preserve the explicit choice
        # once, and ask again if the user left the login page open too long.
        pending = request.session.get("savepagenow") if signed_in else None
        returning = pending and pending["url"] == add_url
        if returning and pending is not None:
            del request.session["savepagenow"]
            # A LAN save must still wait for confirmation after login.
            if pending.get("auto_submit") and public_target and time.time() - pending["time"] < 600:
                return render(request, "core/savepagenow.html", {"url": add_url, "auto_submit": True})

        # Check the original navigation. A POST initiated by this page always
        # looks same-origin, even if a different site sent the browser here.
        site = request.headers.get("Sec-Fetch-Site")
        signed_in_click = (
            signed_in
            and request.headers.get("Sec-Fetch-Mode") == "navigate"
            and request.headers.get("Sec-Fetch-Dest") == "document"
            and request.headers.get("Sec-Fetch-User") == "?1"
        )
        trusted = site == "none" or (site == "same-origin" and not config.IS_LOWER_SECURITY_MODE)
        if public_target and not returning and signed_in_click and trusted:
            return render(request, "core/savepagenow.html", {"url": add_url, "auto_submit": True})
        choose_url = "/add/?url=" + quote(add_url, safe="")
        if not signed_in:
            choose_url = "/admin/login/?next=" + quote(choose_url, safe="/")
        return render(
            request,
            "core/savepagenow.html",
            {
                "url": add_url,
                "public_target": public_target,
                "allow_anonymous": self._anonymous_persona() is not None,
                "signed_in": signed_in,
                "choose_url": choose_url,
                "default_persona": config.DEFAULT_PERSONA if signed_in else "Default",
            },
        )


@render_with_table_view
def live_config_list_view(request: HttpRequest, **kwargs) -> TableContext:
    CONFIGS = get_all_configs()

    assert cast(User, request.user).is_superuser, "Must be a superuser to view configuration settings."

    merged_config = get_config(redact_sensitive=True)

    rows = {
        "Section": [],
        "Key": [],
        "Type": [],
        "Value": [],
        "Source": [],
        "Default": [],
        # "Documentation": [],
        # "Aliases": [],
    }

    for section_id, section in reversed(list(CONFIGS.items())):
        for key in dict(section):
            rows["Section"].append(section_id)  # section.replace('_', ' ').title().replace(' Config', '')
            rows["Key"].append(ItemLink(key, key=key))
            rows["Type"].append(format_html("<code>{}</code>", find_config_type(key)))

            # Use merged config value (includes machine overrides)
            actual_value = merged_config.get(key, dict(section)[key])
            rows["Value"].append(format_html("<code>{}</code>", actual_value))

            # Show where the value comes from
            source = find_config_source(key, merged_config)
            source_colors = {
                "Machine": "light-dark(purple, #c5b0ff)",
                "Environment": "light-dark(blue, var(--blue))",
                "File": "light-dark(green, #81d7aa)",
                "Plugin Default": "light-dark(teal, #7edbd5)",
                "Default": "light-dark(gray, var(--muted))",
            }
            rows["Source"].append(
                format_html('<code style="color: {}">{}</code>', source_colors.get(source, "light-dark(gray, var(--muted))"), source),
            )

            rows["Default"].append(
                format_html(
                    '<a href="https://github.com/search?q=repo%3AArchiveBox%2FArchiveBox+path%3Aconfig+{}&type=code"><code style="text-decoration: underline">{}</code></a>',
                    key,
                    find_config_default(key) or "See here...",
                ),
            )

    section = "CONSTANT"
    for key in CONSTANTS_CONFIG:
        rows["Section"].append(section)  # section.replace('_', ' ').title().replace(' Config', '')
        rows["Key"].append(ItemLink(key, key=key))
        rows["Type"].append(format_html("<code>{}</code>", type(CONSTANTS_CONFIG[key]).__name__))
        rows["Value"].append(format_html("<code>{}</code>", redact_sensitive_config(CONSTANTS_CONFIG).get(key)))
        rows["Source"].append(mark_safe('<code style="color: light-dark(gray, var(--muted))">Constant</code>'))
        rows["Default"].append(
            format_html(
                '<a href="https://github.com/search?q=repo%3AArchiveBox%2FArchiveBox+path%3Aconfig+{}&type=code"><code style="text-decoration: underline">{}</code></a>',
                key,
                find_config_default(key) or "See here...",
            ),
        )

    return TableContext(
        title="Computed Configuration Values",
        table=rows,
    )


@render_with_item_view
def live_config_value_view(request: HttpRequest, key: str, **kwargs) -> ItemContext:
    from archivebox.machine.models import Machine

    assert cast(User, request.user).is_superuser, "Must be a superuser to view configuration settings."

    machine = Machine.current_readonly() or Machine.current()
    merged_config = get_config(machine=machine, redact_sensitive=True)

    # Determine all sources for this config value
    sources_info = []
    runtime_only = key in RUNTIME_REPORTING_CONFIG_KEYS

    machine_admin_url = machine.admin_change_url
    inputs = _config_source_inputs(machine, merged_config)
    for source, values in inputs:
        if key in values and (source == "Environment" or not runtime_only):
            sources_info.append(
                (
                    source,
                    redact_sensitive_config({key: values[key]})[key],
                    "light-dark(blue, var(--blue))" if source == "Environment" else "light-dark(purple, #c5b0ff)",
                ),
            )

    # Default value
    default_val = find_config_default(key)
    if key in plugins.properties:
        sources_info.append(("Plugin Default", default_val, "light-dark(gray, var(--muted))"))
    elif default_val:
        sources_info.append(("Default", default_val, "light-dark(gray, var(--muted))"))

    # Final computed value
    config_source = find_config_source(key, merged_config, source_inputs=inputs)
    final_value = merged_config.get(key)
    is_redacted = final_value == SENSITIVE_CONFIG_VALUE_REDACTED

    # Build sources display
    sources_html = format_html_join(
        mark_safe("<br/>"),
        '<b style="color: {}">{}:</b> <code>{}</code>',
        ((color, source, value) for source, value, color in sources_info),
    )

    aliases = []

    if key in CONSTANTS_CONFIG:
        section_header = format_html(
            '[CONSTANTS]   &nbsp; <b><code style="color: lightgray">{}</code></b> &nbsp; <small>(read-only, hardcoded by ArchiveBox)</small>',
            key,
        )
    elif key in merged_config and not runtime_only:
        section_header = format_html(
            'data / ArchiveBox.conf &nbsp; [{}]  &nbsp; <b><code style="color: lightgray">{}</code></b>',
            find_config_section(key),
            key,
        )
    else:
        section_header = format_html(
            '[DYNAMIC CONFIG]   &nbsp; <b><code style="color: lightgray">{}</code></b> &nbsp; <small>(read-only, calculated at runtime)</small>',
            key,
        )

    definition_url, definition_label = get_config_definition_link(key)
    redacted_message = (
        mark_safe(
            '<b style="color: light-dark(red, #ff9996)">Value is redacted for your security. (Passwords, secrets, API tokens, etc. cannot be viewed in the Web UI)</b><br/><br/>',
        )
        if is_redacted
        else ""
    )
    default_command_value = val.strip("'") if (val := find_config_default(key)) else str(final_value).strip("'")
    machine_config_link = (
        format_html('<br/><a href="{}">→ Edit <code>{}</code> in Machine.config for this server</a>', machine_admin_url, key)
        if machine_admin_url and not runtime_only
        else ""
    )
    machine_config_tip = (
        format_html(
            '<br/><b>Tip:</b> To override <code>{}</code> on this machine, <a href="{}">edit the Machine.config field</a> and add:<br/><code>{}</code>',
            key,
            machine_admin_url,
            f'{{"{key}": "your_value_here"}}',
        )
        if machine_admin_url and key not in CONSTANTS_CONFIG and not runtime_only and config_source != "Environment"
        else ""
    )

    section_data = cast(
        SectionData,
        {
            "name": section_header,
            "description": None,
            "fields": {
                "Key": key,
                "Type": find_config_type(key),
                "Value": final_value,
                "Currently read from": config_source,
            },
            "help_texts": {
                "Key": format_html(
                    """
                <a href="https://github.com/ArchiveBox/ArchiveBox/wiki/Configuration#{}">Documentation</a>  &nbsp;
                <span style="display: {}">
                    Aliases: {}
                </span>
            """,
                    key.lower(),
                    "inline" if aliases else "none",
                    ", ".join(aliases),
                ),
                "Type": format_html(
                    """
                <a href="{}" target="_blank" rel="noopener noreferrer">
                    See full definition in <code>{}</code>...
                </a>
            """,
                    definition_url,
                    definition_label,
                ),
                "Value": format_html(
                    """
                {}
                <br/><hr/><br/>
                <b>Configuration Sources (highest priority first):</b><br/><br/>
                {}
                <br/><br/>
                <p style="display: {}">
                    <i>To change this value, edit <code>data/ArchiveBox.conf</code> or run:</i>
                    <br/><br/>
                    <code>archivebox config --set {}="{}"</code>
                </p>
            """,
                    redacted_message,
                    sources_html,
                    "block" if key in merged_config and key not in CONSTANTS_CONFIG and not runtime_only else "none",
                    key,
                    default_command_value,
                ),
                "Currently read from": format_html(
                    """
                The value shown in the "Value" field comes from the <b>{}</b> source.
                <br/><br/>
                Priority order (highest to lowest):
                <ol>
                    <li><b style="color: light-dark(blue, var(--blue))">Environment</b> - process environment variables</li>
                    <li><b style="color: light-dark(purple, #c5b0ff)">Machine</b> - saved settings
                        {}
                        <br/><b style="color: light-dark(green, #81d7aa)">File</b> - data/ArchiveBox.conf is used when no Machine is available
                    </li>
                    <li><b style="color: light-dark(gray, var(--muted))">Plugin Default</b> - Default value from plugin config.json</li>
                    <li><b style="color: light-dark(gray, var(--muted))">Default</b> - Default value from code</li>
                </ol>
                {}
            """,
                    config_source,
                    machine_config_link,
                    machine_config_tip,
                ),
            },
        },
    )

    return ItemContext(
        slug=key,
        title=key,
        data=[section_data],
    )
