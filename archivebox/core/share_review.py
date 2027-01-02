"""Review only the captures affected by a pending Share action."""

import re
import secrets
import sqlite3
from collections import Counter, defaultdict
from functools import lru_cache
from typing import Any

from django.core.cache import caches
from django.core.exceptions import PermissionDenied
from django.db import OperationalError
from django.db.models import Count, F, Q
from django.http import JsonResponse
from django.template.loader import render_to_string
from django.urls import reverse

from archivebox.core.domain_grouping import domain_key, domain_key_parts, group_domain_key
from archivebox.core.models import Snapshot
from archivebox.core.permissions import can_add_crawl, scoped_records
from archivebox.core.routes_util import domain_favicon_url
from django_abx_search.pagination.db import preview_query_budget, preview_timed_out
from archivebox.personas.models import Persona
from archivebox.personas.state_forms import cookie_domains


def crawl_snapshots(crawls):
    # Match Crawl.update_child_snapshot_permissions. Explicit overrides stay put.
    return Snapshot.objects.filter(crawl__in=crawls).filter(Q(permissions=F("crawl__permissions")) | Q(permissions__isnull=True))


def matches_cookie_domain(host, domains):
    # Match before grouping for display. A host-only cookie for mail.example.org
    # must not flag other hosts under example.org.
    if host in domains:
        return True
    while host:
        if "." + host in domains:
            return True
        host = host.partition(".")[2]
    return False


def record_persona_cookies(snapshot):
    """Remember a cookie match before capture, without storing login data."""
    persona = snapshot.crawl.persona
    if not persona or persona.name.casefold() == "anonymous":
        return
    if "_PERSONA_COOKIES" not in snapshot.config:
        # A later logout cannot remove credentials already present in saved
        # files. Keep this flag across partial retries that retain old outputs.
        try:
            if not matches_cookie_domain(domain_key_parts(snapshot.reversed_domain)[0], cookie_domains(persona)):
                return
        except (OSError, ValueError, sqlite3.Error):
            # Treat unreadable cookie storage as potentially authenticated.
            pass
        config = {**snapshot.config, "_PERSONA_COOKIES": True}
        if not snapshot.safe_update({"config": config}, extra_filter={"config": snapshot.config}, refresh=False):
            raise ValueError("Snapshot settings changed before capture.")
        snapshot.config = config

    # Recheck on retries too. A worker may have stopped after writing the
    # Snapshot marker but before recording a pre-existing share.
    if not persona.burned_at:
        from archivebox.personas.sharing import shared_folder

        if (
            snapshot.config.get("PERMISSIONS") in {"public", "unlisted"}
            or snapshot.shared_with.filter(is_staff=False).exists()
            or (snapshot.folder_id and shared_folder(snapshot.folder))
        ):
            from django.utils import timezone

            Persona.objects.filter(pk=persona.pk, burned_at__isnull=True).update(burned_at=timezone.now())


def rearchive_as_anonymous(request, snapshots, scope):
    from archivebox.cli.archivebox_add import add

    if not can_add_crawl(request):
        raise PermissionDenied
    if scope:
        # A recurring search can include millions of already safe matches.
        # Only recapture sites needing review. A one-time selection is explicit.
        affected = Q(pk__in=[])
        for visibility, pk, hosts in scope:
            if hosts:
                affected |= Q(permissions=visibility, crawl__persona_id=pk or None, reversed_domain__in=hosts)
        snapshots = snapshots.filter(affected)
    # Only submit the original URLs. Do not carry over authentication,
    # folder membership, visibility overrides or the pending grants.
    urls = list(snapshots.order_by().values_list("url", flat=True).distinct().iterator())
    if not urls:
        raise ValueError("No snapshots to re-archive.")
    try:
        crawl, _ = add(
            urls=urls,
            # Depth is zero. Admit exactly the selected seeds even when the
            # ordinary Add form defaults to fewer URLs than this selection.
            max_urls=len(urls),
            persona="Anonymous",
            tag="anonymized",
            label="Re-Archive as Anonymous",
            created_by_id=request.user.pk,
            bg=True,
            config={"ONLY_NEW": False},
        )
    except ValueError as exc:
        raise ValueError("Could not re-archive this selection. Check the URLs and crawl settings.") from exc
    return {"redirect": reverse("admin:crawls_crawl_change", args=[crawl.pk])}


def confirm_share(request, snapshots, *, visibility=None, audience=(), destination="", files=True, signer=None, previous=None):
    """Review one draft, returning a durable grant only for a recurring share."""
    action = request.POST.get("share_action", "save")
    if action not in {"save", "confirmed", "anonymize"}:
        raise ValueError("Invalid sharing action.")
    if visibility == "private" and all(role == "Owner" for _, _, role in audience):
        if action == "anonymize":
            raise ValueError("No captures to re-archive.")
        return "", None
    scope, html = capture_share(request, snapshots, destination, visibility=visibility, audience=audience, files=files)
    approval = signer.sign_object(scope, compress=True) if signer else ""
    if not html or (approval and approval == previous and action != "anonymize"):
        if action == "anonymize":
            raise ValueError("This selection has changed. Review it again.")
        return approval, None

    # A crawl can finish while the warning is open. Only newly exposed Personas
    # need another review. Keep snapshot IDs, counts and hosts out of this check.
    # The saved grant still restricts unattended exports to reviewed login domains.
    personas = {pk for _, pk, hosts in scope if hosts}
    target = signer.signature("review") if signer else (visibility, audience)
    context = (request.user.pk, request.path, target)
    cache = caches["search_results"]
    key = "share-confirm:" + request.POST.get("confirmation", "")[:64]
    reviewed, allowed = cache.get(key, (None, set())) if action != "save" else (None, set())
    # Only one request may consume a review. The browser gets an opaque key,
    # never private Persona IDs or authority to choose what was approved.
    if reviewed != context or not personas <= allowed or not cache.delete(key):
        token = secrets.token_hex(24)
        cache.set("share-confirm:" + token, (context, personas), 3600)
        return "", {"review": html, "confirmation": token}
    if action == "anonymize":
        return "", rearchive_as_anonymous(request, snapshots, scope if signer else ())
    return approval, None


def review_share(request, snapshots, visibility, audience=()):
    try:
        _, result = confirm_share(request, snapshots, visibility=visibility, audience=audience)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    return JsonResponse(result) if result else None


def share_url(request, snapshots):
    from django.db.models.expressions import RawSQL

    # Staff grants reference generated many-to-many models that cannot be
    # pickled. Cache Django's parameterized subquery, never millions of IDs.
    # The Library still intersects it with the viewer's live permissions.
    key = secrets.token_hex(16)
    query = snapshots.order_by().values("pk").query
    selection = RawSQL(*query.get_compiler(using=snapshots.db).as_sql(), output_field=Snapshot._meta.pk)
    caches["search_results"].set(f"share:{request.user.pk}:{key}", selection, 3600)
    return reverse("admin:core_snapshot_changelist") + "?share=" + key


def capture_share(request, snapshots, destination="", *, visibility=None, audience=(), files=True, user=None):
    """Build the same Persona review for a one-time share or a recurring selection."""
    # A one-time share has a target visibility. A recurring share follows the
    # current permissions of each match, including changes after approval.
    groups = defaultdict(Counter)
    counts = Counter()
    recorded = defaultdict(Counter)
    fields = ["crawl__persona_id", "reversed_domain"]
    if destination:
        fields.append("permissions")
    rows = (
        snapshots.order_by()
        .values(*fields)
        .annotate(total=Count("pk"), with_cookies=Count("pk", filter=Q(config__has_key="_PERSONA_COOKIES")))
    )
    try:
        with preview_query_budget(rows.db, milliseconds=2000):
            for row in rows.iterator():
                access = row.get("permissions", visibility)
                counts[access] += row["total"]
                group_key = (access, row["crawl__persona_id"] if files else None)
                key = row["reversed_domain"] or ""
                groups[group_key][key] += row["total"]
                if files and row["with_cookies"]:
                    recorded[group_key][key] += row["with_cookies"]
    except OperationalError as error:
        if not preview_timed_out(error):
            raise
        raise ValueError("Could not review these captures. Try a smaller selection.") from error

    personas = Persona.objects.only("name", "created_by", "config").in_bulk({pk for _, pk in groups if pk})
    if request is not None:
        user = request.user
    visible = set()
    if user is None:  # Local system CLI
        visible = set(personas)
    elif user.has_perm("personas.view_persona") or user.has_perm("personas.change_persona"):
        visible = set(scoped_records(user, Persona.objects.filter(pk__in=personas)).values_list("pk", flat=True))
    profiles: list[dict[str, Any]] = []
    scope = []
    logins = unknown = False
    group = lru_cache(maxsize=8192)(group_domain_key)
    cookies_for = lru_cache(maxsize=None)(cookie_domains)
    for (access, pk), hosts in groups.items():
        persona = personas.get(pk)
        anonymous = bool(persona and persona.name.casefold() == "anonymous")
        exposed = (
            destination
            or visibility != "private"
            or any(uid != persona.created_by_id if persona else role != "Owner" for uid, _, role in audience)
        )
        try:
            cookies = cookies_for(persona) if persona and exposed and not anonymous else set()
        except (OSError, ValueError, sqlite3.Error) as exc:
            raise ValueError("Could not review these captures. Try again.") from exc

        # Match exact hosts before grouping. A parent cookie can cover several
        # services, but approval for one must never authorize its siblings.
        current = {key for key in hosts if matches_cookie_domain(domain_key_parts(key)[0], cookies)} if cookies else set()
        # A signed-out Persona may have visited this host both before and
        # after login. Only flagged rows belong in its historical count.
        affected = recorded[access, pk].copy() if exposed else Counter()
        for key in current:
            affected[key] = hosts[key]
        logins |= bool(affected)
        missing = files and not persona
        unknown |= missing
        private = bool(destination) and access == "private"
        if destination or affected:
            scope.append([access, str(pk or ""), sorted(hosts if missing else affected)])
        # Keep one profile per Persona and visibility. When only some sites
        # have cookies, label those sites alone as dangerous.
        domains = Counter()
        for key, count in (affected or hosts).items():
            host = domain_key_parts(key)[0] if destination else group(key)[0]
            domains[host] += count
        if destination and (affected or missing) and len(domains) > 100:
            raise ValueError("Choose a smaller selection to review all sites.")
        subset = snapshots
        if files:
            subset = subset.filter(crawl__persona_id=pk)
        if destination:
            subset = subset.filter(permissions=access)
        if affected:
            subset = subset.filter(Q(reversed_domain__in=current) | Q(config__has_key="_PERSONA_COOKIES"))
        name = persona.name if persona and (pk in visible or anonymous) else "Private persona" if persona else "Unknown persona"
        profiles.append(
            dict(
                name=name if files else "URLs and tags",
                url=reverse("admin:personas_persona_change", args=[pk]) if pk in visible else "",
                anonymous=anonymous,
                logged_in=bool(affected),
                dangerous=bool(affected or private or (destination and missing)),
                unlisted=bool(destination) and access == "unlisted",
                count=sum(domains.values()),
                domains=domains,
                subset=subset,
            ),
        )

    scope.sort()
    if not logins and not (destination and (unknown or counts["private"] or counts["unlisted"])):
        return scope, ""
    profiles.sort(key=lambda p: (not p["anonymous"], not p["dangerous"], -p["count"]))
    if request is None:
        # Terminals need the same reviewed sites and counts, without web links.
        lines = [f"{counts['private']} private, {counts['unlisted']} unlisted"]
        if logins or unknown:
            lines.append("Logged-in captures can expose credentials.")
        for profile in profiles:
            label = "logged-in " if profile["logged_in"] else ""
            count = profile["count"]
            sites = ", ".join(host for host, _ in profile["domains"].most_common(100))
            status = "Dangerous to share" if profile["dangerous"] else "Unlisted" if profile["unlisted"] else "Safe to share"
            lines.append(f"{profile['name']} · {count} {label}snapshot{'s' if count != 1 else ''} · {status} · {sites}")
        return scope, "\n".join(lines)

    favicon = lru_cache(maxsize=1024)(domain_favicon_url)
    for profile in profiles:
        # Limit HTML and favicon lookups even for a collection spanning millions of hosts.
        profile["snapshots_url"] = share_url(request, profile.pop("subset"))
        domains = profile["domains"]
        profile["domains"] = [(host, favicon(f"https://{host}")) for host, _ in domains.most_common(100) if host]
        profile["more"] = max(0, len(domains) - 4)
        profile["remaining"] = max(0, len(domains) - 100)
    html = render_to_string(
        "admin/share.html#review",
        dict(
            profiles=profiles,
            total=sum(counts.values()),
            total_url=share_url(request, snapshots),
            private_url=share_url(request, snapshots.filter(permissions="private")) if destination and counts["private"] else "",
            unlisted_url=share_url(request, snapshots.filter(permissions="unlisted")) if destination and counts["unlisted"] else "",
            destination=destination,
            audience=audience,
            visibility=visibility,
            logins=logins,
            unknown=unknown,
            private=counts["private"],
            unlisted=counts["unlisted"],
            files=files,
            can_add=can_add_crawl(request) and (logins or unknown),
        ),
    )
    return scope, html


def approved_captures(snapshots, scope, *, files=True):
    """Reapply consent to current rows, including cookies added after the review."""
    allowed = Q(pk__in=[]) if files else Q(permissions="public")
    personas = Persona.objects.only("name", "config").in_bulk({pk for _, pk, _ in scope if pk})
    by_id = {str(pk): persona for pk, persona in personas.items()}
    for visibility, pk, hosts in scope:
        selection = Q(permissions=visibility)
        if files:
            if not pk:
                # Imported recordings with no known Persona cannot imply
                # permission for other sites with missing provenance.
                selection &= Q(crawl__persona__isnull=True, reversed_domain__in=hosts)
            else:
                persona = by_id.get(pk)
                if not persona:
                    continue
                selection &= Q(crawl__persona_id=pk)
                blocked = Q(config__has_key="_PERSONA_COOKIES")
                if persona.name.casefold() != "anonymous":
                    # Filter in SQL so a new row cannot arrive between a
                    # preflight scan and opening the actual publication cursor.
                    patterns = []
                    try:
                        cookies = cookie_domains(persona)
                    except (OSError, ValueError, sqlite3.Error):
                        # An unreadable profile must not let an unattended
                        # publication send newly authenticated captures.
                        continue
                    for cookie in cookies:
                        key = re.escape(domain_key(cookie.lstrip(".")))
                        suffix = r"(?:[.]|$)" if cookie.startswith(".") else "$"
                        patterns.append(key + suffix)
                    if patterns:
                        # One OR per cookie can exhaust SQLite's expression depth
                        # on an ordinary long-lived browser profile.
                        pattern = r"^(?:[0-9]+:)?(?:" + "|".join(patterns) + ")"
                        blocked |= Q(reversed_domain__regex=pattern)
                selection &= ~blocked | Q(reversed_domain__in=hosts)
        allowed |= selection
    return snapshots.filter(allowed)
