"""Remember first access to logged-in captures by a non-staff user."""

import sqlite3

from django.db import transaction
from django.utils import timezone

from archivebox.core.domain_grouping import domain_key_parts
from archivebox.core.models import Folder, Snapshot
from archivebox.core.permissions import folder_descendants
from archivebox.core.share_review import matches_cookie_domain
from archivebox.personas.models import Persona
from archivebox.personas.state_forms import cookie_domains


def login_domains(persona):
    # Match the share warning even for captures made before cookie usage
    # was recorded. An unreadable profile cannot rule out exposure.
    try:
        return cookie_domains(persona)
    except (OSError, ValueError, sqlite3.Error):
        return None


def mark_shared_personas(snapshots):
    # A linked profile may need a remote read. Never hold the grant's
    # write transaction open during that read, or mark a rolled-back grant.
    shared_at = timezone.now()
    transaction.on_commit(lambda: _record_exposure(snapshots, shared_at))


def _record_exposure(snapshots, shared_at):
    # Group in SQL. Sharing a folder must never walk archived files or
    # materialize every matching Snapshot in the web process.
    rows = snapshots.filter(crawl__persona__burned_at__isnull=True).exclude(crawl__persona=None)
    rows = rows.exclude(crawl__persona__name__iexact="Anonymous").order_by()
    affected = set(rows.filter(config__has_key="_PERSONA_COOKIES").values_list("crawl__persona_id", flat=True).distinct())
    domains = {}
    for pk, key in rows.exclude(crawl__persona_id__in=affected).values_list("crawl__persona_id", "reversed_domain").distinct().iterator():
        if pk in affected:
            continue
        if pk not in domains:
            persona = Persona.objects.filter(pk=pk).first()
            if not persona:
                continue
            domains[pk] = login_domains(persona)
        if domains[pk] is None or matches_cookie_domain(domain_key_parts(key)[0], domains[pk]):
            affected.add(pk)
    # A new recipient must never move the first exposure timestamp forward.
    Persona.objects.filter(pk__in=affected, burned_at__isnull=True).update(burned_at=shared_at)


def record_grant(sender, instance, action, pk_set, model, **kwargs):
    # Both direct grants and accepted invitations add a Viewer. Observe the
    # actual grant rather than opening the share sheet or sending an email.
    if action != "post_add" or not pk_set or not model.objects.filter(pk__in=pk_set, is_staff=False).exists():
        return
    if isinstance(instance, Folder):
        # A saved search shares only its definition. Access follows stored
        # membership, including folders nested below the shared folder.
        rows = Snapshot.objects.filter(folder_id__in=folder_descendants({instance.pk}))
    else:
        rows = Snapshot.objects.filter(pk=instance.pk)
    mark_shared_personas(rows)


def shared_folder(folder):
    parents = Folder.ancestor_map([folder])
    return Folder.shared_with.through.objects.filter(folder_id__in=parents, user__is_staff=False).exists()


def check_membership(sender, instance, update_fields, raw, **kwargs):
    # A full save includes every field even for a rename. Compare the stored
    # parent before writing, so editing metadata never scans a shared subtree.
    instance._check_sharing = False
    if raw or (sender is Folder and instance._state.adding):
        return
    field = "parent" if sender is Folder else "folder"
    target = getattr(instance, field + "_id") if update_fields is None or {field, field + "_id"} & update_fields else None
    publishing = (
        sender is Snapshot
        and (update_fields is None or "config" in update_fields)
        and instance.config.get("PERMISSIONS") in {"public", "unlisted"}
        and (not instance._state.adding or "_PERSONA_COOKIES" in instance.config)
    )
    if not target and not publishing:
        return
    if not instance._state.adding:
        old = sender.objects.filter(pk=instance.pk).values(field + "_id", "permissions").first()
        if old and old[field + "_id"] == target:
            target = None
        if old and old["permissions"] != "private":
            publishing = False
    instance._check_sharing = publishing or (target and shared_folder(getattr(instance, field)))


def record_membership(sender, instance, **kwargs):
    if vars(instance).pop("_check_sharing", False):
        if sender is Folder:
            mark_shared_personas(Snapshot.objects.filter(folder_id__in=folder_descendants({instance.pk})))
        else:
            mark_shared_personas(Snapshot.objects.filter(pk=instance.pk))
