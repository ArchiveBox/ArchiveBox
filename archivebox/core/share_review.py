"""Review only the captures affected by a pending Share action."""

import json
import sqlite3
from collections import Counter, defaultdict
from functools import lru_cache
from typing import Any

from django.core.exceptions import PermissionDenied
from django.db import OperationalError
from django.db.models import Count, F, Q
from django.http import JsonResponse
from django.template.loader import render_to_string
from django.urls import reverse

from archivebox.core.domain_grouping import domain_key_parts, group_domain_key
from archivebox.core.models import Snapshot
from archivebox.core.permissions import can_add_crawl, scoped_records
from archivebox.core.routes_util import domain_favicon_url
from archivebox.misc.db import preview_query_budget, preview_timed_out
from archivebox.personas.models import Persona
from archivebox.personas.state_forms import cookie_domains
from archivebox.storage.backends import archive_storage


def crawl_snapshots(crawls):
    # Match Crawl.update_child_snapshot_permissions. Explicit overrides stay put.
    return Snapshot.objects.filter(crawl__in=crawls).filter(Q(permissions=F("crawl__permissions")) | Q(permissions__isnull=True))


def sent_cookie(snapshot):
    # A saved request can outlive the login. A response Set-Cookie alone
    # says nothing about the credentials used to fetch this page.
    storage = archive_storage()
    path = snapshot.output_dir.relative_to(storage.location) / "headers/headers.json"
    try:
        with storage.open(str(path)) as stream:
            record = json.loads(stream.read(1024 * 1024))
    except (OSError, ValueError):
        return False
    headers = record.get("request_headers") if isinstance(record, dict) else None
    return isinstance(headers, dict) and any(k.lower() == "cookie" and v for k, v in headers.items())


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


def review_share(request, snapshots, visibility, audience=()):
    action = request.POST.get("share_action")
    if action in (None, "confirmed"):
        return None
    if action not in {"save", "anonymize"}:
        return JsonResponse({"error": "Invalid sharing action."}, status=400)
    if action == "anonymize":
        from archivebox.cli.archivebox_add import add

        if not can_add_crawl(request):
            raise PermissionDenied
        # Only submit the original URLs. Do not carry over authentication,
        # folder membership, visibility overrides or the pending grants.
        urls = list(snapshots.order_by().values_list("url", flat=True).distinct().iterator())
        if not urls:
            return JsonResponse({"error": "No snapshots to re-archive."}, status=400)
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
        except ValueError:
            return JsonResponse({"error": "Could not re-archive this selection. Check the URLs and crawl settings."}, status=400)
        return JsonResponse({"redirect": reverse("admin:crawls_crawl_change", args=[crawl.pk])})

    if visibility == "private" and all(role == "Owner" for _, _, role in audience):
        return None
    # Group once in SQL. Read each persona once, never one archive file
    # per snapshot when sharing a crawl, folder or bulk selection.
    groups = defaultdict(Counter)
    group = lru_cache(maxsize=8192)(group_domain_key)
    rows = snapshots.order_by().values("crawl__persona_id", "reversed_domain").annotate(total=Count("pk"))
    try:
        with preview_query_budget(rows.db, milliseconds=2000):
            for row in rows.iterator():
                groups[row["crawl__persona_id"]][row["reversed_domain"] or ""] += row["total"]
    except OperationalError as error:
        if not preview_timed_out(error):
            raise
        return JsonResponse({"error": "Could not review these captures. Try a smaller selection."}, status=503)

    if not groups:
        return None
    personas = Persona.objects.only("name", "created_by", "config").in_bulk(pk for pk in groups if pk)
    visible = set()
    if request.user.has_perm("personas.view_persona") or request.user.has_perm("personas.change_persona"):
        visible = set(scoped_records(request.user, Persona.objects.filter(pk__in=personas)).values_list("pk", flat=True))
    profiles: list[dict[str, Any]] = []
    total = sum(sum(hosts.values()) for hosts in groups.values())
    for pk, hosts in groups.items():
        persona = personas.get(pk)
        anonymous = bool(persona and persona.name.casefold() == "anonymous")
        exposed = visibility != "private" or any(uid != persona.created_by_id if persona else role != "Owner" for uid, _, role in audience)
        try:
            cookies = cookie_domains(persona) if persona and exposed and not anonymous else set()
        except (OSError, ValueError, sqlite3.Error):
            return JsonResponse({"error": "Could not review these captures. Try again."}, status=503)
        # Keep one row per persona. Group only matching hosts in the warning
        # so sibling hosts cannot give the same domain two different labels.
        affected = {key: n for key, n in hosts.items() if matches_cookie_domain(domain_key_parts(key)[0], cookies)} if cookies else {}
        if total == 1 and exposed and not anonymous and not affected and sent_cookie(snapshots.get()):
            affected = hosts
        domains = Counter()
        for key, count in (affected or hosts).items():
            domains[group(key)[0]] += count
        profiles.append(
            dict(
                name=persona.name if persona and (pk in visible or anonymous) else "Private persona" if persona else "Unknown persona",
                url=reverse("admin:personas_persona_change", args=[pk]) if pk in visible else "",
                anonymous=anonymous,
                dangerous=bool(affected),
                count=sum(domains.values()),
                domains=domains,
            ),
        )
    if not any(p["dangerous"] for p in profiles):
        return None
    profiles.sort(key=lambda p: (not p["anonymous"], not p["dangerous"], -p["count"]))
    favicon = lru_cache(maxsize=1024)(domain_favicon_url)
    for profile in profiles:
        # Limit HTML and favicon lookups even for a collection spanning millions of hosts.
        domains = profile["domains"]
        profile["domains"] = [(host, favicon(f"https://{host}")) for host, _ in domains.most_common(100) if host]
        profile["more"] = max(0, len(domains) - 4)
        profile["remaining"] = max(0, len(domains) - 100)
    context = dict(
        visibility=visibility,
        audience=audience,
        profiles=profiles,
        total=total,
        can_add=can_add_crawl(request),
    )
    return JsonResponse({"review": render_to_string("admin/share.html#review", context)})
