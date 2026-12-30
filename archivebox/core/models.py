__package__ = "archivebox.core"

import json
import logging
import os
import re
import uuid
from collections.abc import Iterable, Mapping, Sequence
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from itertools import batched
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Optional, cast
from urllib.parse import urlparse, urlsplit

from django.conf import settings
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.core.cache import caches
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import IntegrityError, connections, models, transaction
from django.db.models import F, Q, QuerySet, Sum, Value
from django.db.models.fields.json import KT
from django.db.models.functions import (
    Coalesce,
    Greatest,
)
from django.urls import reverse_lazy
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.safestring import mark_safe
from django.utils.text import slugify

from django_queryset_pagination.models import PagedQuerySet
from archivebox.base_models.models import (
    ModelWithConfig,
    ModelWithDeleteAfter,
    ModelWithHealthStats,
    ModelWithNotes,
    ModelWithOutputDir,
    ModelWithURLs,
    get_or_create_system_user_pk,
)
from archivebox.config import CONSTANTS
from archivebox.config.common import get_config, rprint
from archivebox.core.domain_grouping import ReversedDomain, ReversedDomainField, domain_key
from archivebox.crawls.models import Crawl
from archivebox.machine.models import Binary
from archivebox.misc.system import atomic_write
from archivebox.misc.util import (
    domain as url_domain,
)
from archivebox.misc.util import (
    equivalent_urls,
    htmldecode,
    iri_to_uri,
    is_public_target,
    parse_date,
    resolve_public_targets,
    sanitize_html_text,
    to_json,
    ts_to_date_str,
    validate_url,
)
from archivebox.plugins.discovery import (
    get_plugin_icon,
    get_plugin_name,
    get_plugins,
)
from django_compact_uuid import CompactUUIDField, UUIDSuffix, compact_uuid, uuid7
from archivebox.workers.models import ACTIVE_STATE_LEASE_SECONDS, RETRY_AT_MAX, ModelWithQueue

if TYPE_CHECKING:
    from django.db.models.fields.related_descriptors import RelatedManager
    from archivebox.importers.models import ImporterSource
    from archivebox.config.common import ArchiveBoxBaseConfig


class ShareInvitation(models.Model):
    snapshot_id: uuid.UUID | None
    # Pending email invitations must be revocable before an account exists.
    # Only accepting the invitation creates a normal, individual Viewer grant.
    email = models.EmailField()
    snapshot = models.ForeignKey("Snapshot", null=True, on_delete=models.CASCADE, related_name="+")
    folder = models.ForeignKey("Folder", null=True, on_delete=models.CASCADE, related_name="+")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(snapshot__isnull=False, folder__isnull=True) | models.Q(snapshot__isnull=True, folder__isnull=False),
                name="share_invitation_one_record",
            ),
        ]


class FolderQuerySet(models.QuerySet):
    def matching_name(self, term):
        if not term:
            return self
        matches = Q(name__icontains=term)
        parts = term.split(" / ")
        if len(parts) > 1 and all(parts):
            path = Q()
            for depth, part in enumerate(reversed(parts)):
                prefix = "parent__" * depth
                path &= Q(**{f"{prefix}name__icontains": part})
                if depth and self.query.where:
                    path &= Q(**{f"{prefix}pk__in": self.order_by().values("pk")})
            matches |= path
        return self.filter(matches)

    def picker_page(self, *, limit, term="", destination=False, after=None, exclude=None):
        """Return matching IDs and breadcrumbs in sidebar order, including across pages."""
        db = connections[self.db]
        table = db.ops.quote_name(self.model._meta.db_table)
        # Keep membership (including destination eligibility) in the ORM. The
        # recursive part has no Django equivalent and is shared by SQLite/Postgres.
        candidates = self.matching_name(term)
        if destination:
            candidates = candidates.destinations()
        matches, params = candidates.order_by().values("pk").query.get_compiler(using=self.db).as_sql()
        params = list(params)
        # The original queryset defines visibility. Search and destination
        # filters can omit a readable parent without hiding its breadcrumb.
        parent_filter = ""
        if self.query.where:
            visible, bindings = self.order_by().values("pk").query.get_compiler(using=self.db).as_sql()
            parent_filter = f"AND f.parent_id IN ({visible})"
            params.extend(bindings)
        excluded = ""
        if exclude:
            excluded = "WHERE f.id <> %s"
            params.append(self.model._meta.pk.get_db_prep_value(exclude, db))
        # The key is an encoded sequence, even when names use a locale with
        # numeric collation. Compare its bytes consistently for sort and seek.
        collation = '"C"' if db.vendor == "postgresql" else "BINARY"
        sort_key = f"tree.sort_key COLLATE {collation}"
        continuation = ""
        if after:
            continuation = f"WHERE {sort_key} > (SELECT sort_key FROM tree WHERE id = %s)"
            params.append(self.model._meta.pk.get_db_prep_value(after, db))
        # Rank siblings, not the whole list. Fixed-width numeric components make
        # a parent's key a prefix of every descendant's key, even at page breaks.
        # Ascend from matches first so a rare search only sorts its own branches.
        # Rank all visible roots together, including children of hidden parents,
        # so different grants never reuse a cursor position.
        sql = f"""
            WITH RECURSIVE matches(id) AS ({matches}),
            ancestors(id) AS (
                SELECT id FROM matches
                UNION
                SELECT f.parent_id FROM {table} f JOIN ancestors a ON f.id = a.id
                WHERE f.parent_id IS NOT NULL {parent_filter}
            ),
            siblings AS (
                SELECT f.id, parent.id AS parent_id, f.name,
                       CAST(1000000000000000000 + ROW_NUMBER() OVER (
                           PARTITION BY parent.id ORDER BY f.position, f.name COLLATE {collation}, f.id
                       ) AS TEXT) AS step
                FROM {table} f JOIN ancestors a ON a.id = f.id
                LEFT JOIN ancestors parent ON parent.id = f.parent_id {excluded}
            ),
            tree(id, label, sort_key) AS (
                SELECT id, CAST(name AS TEXT), step FROM siblings WHERE parent_id IS NULL
                UNION ALL
                SELECT s.id, t.label || ' / ' || s.name, t.sort_key || s.step
                FROM tree t JOIN siblings s ON s.parent_id = t.id
            )
            SELECT tree.id, tree.label FROM tree JOIN matches ON matches.id = tree.id
            {continuation} ORDER BY {sort_key} LIMIT %s
        """
        with db.cursor() as cursor:
            cursor.execute(sql, [*params, limit])
            return [{"id": str(compact_uuid(pk)), "name": name} for pk, name in cursor.fetchall()]

    def destinations(self):
        from archivebox.core.smart_folders import CHILDREN_RULES

        container = {f"rules__{key}": value for key, value in CHILDREN_RULES.items()}
        return self.filter(Q(rules__isnull=True) | Q(rules__query__isnull=True, **container))

    def update(self, **kwargs):
        from archivebox.api.webhook_events import track_model_update

        with track_model_update(self, kwargs):
            return super().update(**kwargs)


if TYPE_CHECKING:
    # as_manager() copies these queryset methods onto the manager at runtime.
    class FolderManager(models.Manager["Folder"]):
        def matching_name(self, term: str) -> FolderQuerySet: ...
        def destinations(self) -> FolderQuerySet: ...


class Folder(models.Model):
    """A virtual collection; organizing captures never moves their archived files."""

    if TYPE_CHECKING:
        objects: FolderManager
        # Populated on the instances returned by the folder tree and sidebar queries.
        level: int
        has_children: bool
        can_write: bool
        sidebar_children_loaded: bool
        sidebar_children_next: str
        export_urls: dict[str, str]
    else:
        objects = FolderQuerySet.as_manager()
    snapshots: "RelatedManager[Snapshot]"
    path_label: str
    parent_id: uuid.UUID | None
    created_by_id: int | None
    owner_id: int | None
    children: "RelatedManager[Folder]"
    importer_sources: "RelatedManager[ImporterSource]"
    emoji: str = "📁"

    id = CompactUUIDField(primary_key=True, default=uuid7, editable=False, unique=True)
    created_by = models.ForeignKey(get_user_model(), null=True, blank=True, on_delete=models.SET_NULL, related_name="folder_set")
    permissions = models.CharField(max_length=16, choices=[("public", "Public"), ("private", "Private")], default="public")
    name = models.CharField(max_length=100)
    # Transfers preserve the original creator and archived files.
    owner = models.ForeignKey(get_user_model(), on_delete=models.PROTECT, null=True, blank=True, related_name="+", editable=False)
    shared_with = models.ManyToManyField(settings.AUTH_USER_MODEL, blank=True, related_name="+", editable=False)
    editors = models.ManyToManyField(settings.AUTH_USER_MODEL, blank=True, related_name="+", editable=False)
    parent = models.ForeignKey("self", null=True, blank=True, on_delete=models.SET_NULL, related_name="children")
    position = models.PositiveIntegerField(default=0)
    rules = models.JSONField(null=True, blank=True, default=None)

    class Meta:
        ordering = ("position", "name", "pk")
        constraints = [
            models.UniqueConstraint(fields=["parent", "name"], name="unique_folder_name_per_parent"),
            models.UniqueConstraint(fields=["name"], condition=Q(parent__isnull=True), name="unique_root_folder_name"),
        ]

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        self.name = htmldecode(sanitize_html_text(self.name)).strip()
        if not self.name:
            raise ValidationError({"name": "Enter a folder name."})
        parent_id = self.parent_id
        seen = {self.pk} if self.pk else set()
        while parent_id:
            if parent_id in seen:
                raise ValidationError({"parent": "Folders cannot contain a cycle."})
            seen.add(parent_id)
            parent_id = type(self).objects.filter(pk=parent_id).values_list("parent_id", flat=True).first()

        if not self._state.adding:
            previous = type(self).objects.filter(pk=self.pk).values("rules").first()
            if previous and (previous["rules"] is None) != (self.rules is None):
                raise ValidationError({"rules": "Folder type cannot be changed."})
        from archivebox.core.smart_folders import RuleQuery

        folders = {str(folder.pk): folder for folder in type(self).objects.all()}
        folders[str(self.pk)] = self
        compiler = RuleQuery(folders.values(), validate=True)
        for folder in folders.values():
            compiler.folder(folder.pk)
        if self.children.exists() and not self.is_container:
            raise ValidationError({"rules": "A parent folder selects its children."})

    @property
    def is_smart(self):
        return self.rules is not None

    @property
    def plugin(self) -> str | None:
        from archivebox.plugins.discovery import get_plugin_apps

        # Legacy folders have random IDs. Only the original system-created
        # Media Types child can belong to a viewer. The selected viewer is
        # editable and can also be used by any number of personal folders.
        if not self.is_smart or self.created_by_id or not self.parent_id:
            return None
        if self.parent.parent_id or self.parent.name.removesuffix(" (smart)") != "🗂️ Media Types":
            return None
        for plugin, app in get_plugin_apps().items():
            if getattr(app, "MEDIA_FOLDER", {}).get("name") == self.name:
                return plugin
        return None

    @property
    def is_default(self) -> bool:
        if self.rules is None or self.created_by_id:
            return False
        if not self.parent_id:
            return self.name.removesuffix(" (smart)") in {"📥 Inbox", "⭐️ Favorites", "🗂️ Media Types", "Sizes", "Years"}
        if self.parent.parent_id:
            return False
        group = self.parent.name.removesuffix(" (smart)")
        if group == "🗂️ Media Types":
            return self.plugin is not None
        if group == "Sizes":
            return self.name in {">1GB", ">250mb", ">50mb", ">20mb", "<1mb"}
        # Years is the set installed at initialization, not a rolling window.
        return group == "Years" and bool(re.fullmatch(r"[0-9]{4}", self.name)) and self.rules.get("query") == f"bookmarked:{self.name}"

    @property
    def is_container(self):
        from archivebox.core.smart_folders import CHILDREN_RULES

        return (
            self.rules is not None
            and {key: value for key, value in self.rules.items() if key not in {"limit", "sort", "viewer"}} == CHILDREN_RULES
        )

    def save(self, *args, **kwargs):
        from archivebox.api.webhook_membership import track_membership

        with track_membership():
            self.full_clean()
            super().save(*args, **kwargs)
            # Only folder metadata is atomic. Never hold that transaction while
            # moving the (potentially million-row) snapshot membership.
            if self.parent_id and set(kwargs.get("update_fields") or ()) != {"name"}:
                type(self).objects.get(pk=self.parent_id).collect_children()

    def collect_children(self):
        """Turn a parent into a dynamic union, keeping its former contents in Items."""
        from archivebox.core.smart_folders import CHILDREN_RULES

        cls = type(self)
        parent = cls.objects.get(pk=self.pk)
        if not parent.children.exists():
            return
        old_rules = parent.rules if not parent.is_container else None
        has_items = Snapshot.objects.filter(folder_id=self.pk).exists() or Crawl.objects.filter(folder_id=self.pk).exists()
        destination = None
        if old_rules is not None or has_items:
            name, suffix = "Items", 1
            while True:
                existing = parent.children.filter(name=name).first()
                if existing is None:
                    destination = cls(name=name, parent=parent, created_by_id=parent.created_by_id, rules=old_rules)
                    # This internal child must not recursively normalize its parent.
                    models.Model.save(destination, force_insert=True)
                    break
                if old_rules is None and not existing.is_smart and not existing.children.exists():
                    destination = existing
                    break
                suffix += 1
                name = f"Items ({suffix})"
        rules = parent.rules if parent.is_container else CHILDREN_RULES
        cls.objects.filter(pk=self.pk).update(rules=rules)
        self.rules = rules

        def move_items():
            target = destination
            if target and has_items:
                if target.is_smart:
                    target = cls.objects.get(pk=self.pk).items_destination()
                self.move_snapshots(Snapshot.objects.filter(folder_id=self.pk), target.pk, notify=False)
                while ids := list(Crawl.objects.filter(folder_id=self.pk).values_list("pk", flat=True)[:500]):
                    Crawl.objects.filter(pk__in=ids, folder_id=self.pk).update(folder_id=target.pk)

        transaction.on_commit(move_items)

    def items_destination(self):
        name, suffix = "Items", 1
        while True:
            item, _ = type(self).objects.get_or_create(parent=self, name=name, defaults={"created_by_id": self.created_by_id})
            if not item.is_smart and not item.children.exists():
                return item
            suffix += 1
            name = f"Items ({suffix})"

    @classmethod
    def destination(cls, folder_id):
        if not folder_id:
            return None
        folder = cls.objects.get(pk=folder_id)
        if folder.is_container or folder.children.exists():
            return folder.items_destination().pk
        if folder.is_smart:
            raise ValidationError({"folder": "Choose a regular folder as the destination."})
        return folder.pk

    @classmethod
    def move_snapshots(cls, queryset, destination_id, *, notify=True):
        from archivebox.core.signals import snapshot_folders_changed
        from archivebox.core.smart_folders import RuleQuery

        if source := getattr(queryset.query, "_folder_selection", None):
            queryset = queryset.filter(RuleQuery(freeze_limits=True).folder(source))
        destination_id = cls.destination(destination_id)
        # Correlate membership so the outer keyset walk uses the existing PK
        # index, rather than sorting the entire source folder again per page.
        membership = queryset.exclude(folder_id=destination_id).filter(pk=models.OuterRef("pk"))
        candidates = Snapshot.objects.filter(models.Exists(membership)).order_by("pk")
        last, count = None, 0
        while True:
            page = candidates.filter(pk__gt=last) if last else candidates
            rows = list(page.values_list("pk", "folder_id")[:500])
            if not rows:
                break
            last = rows[-1][0]
            count += Snapshot.objects.filter(pk__in=[pk for pk, _ in rows]).update(folder_id=destination_id, modified_at=timezone.now())
            if notify:
                snapshot_folders_changed.send(
                    sender=Snapshot,
                    changes=[{"snapshot_id": pk, "before": previous, "after": destination_id} for pk, previous in rows],
                )
        return count

    @classmethod
    def select_snapshots(cls, queryset, folder_id):
        return queryset.in_folder(folder_id)

    @classmethod
    def tree(cls, *, public=False, path_pattern=None, request=None, folders=None):
        from archivebox.core.permissions import PERMISSIONS_PUBLIC

        # Folder names belong to the folder and its ancestors. Reading the
        # sidebar must never execute the saved searches behind those names.
        from archivebox.core.permissions import accessible_folders

        member = request.user if public and request is not None and request.user.is_active else None
        allowed = set(accessible_folders(member)) if member is not None and not member.is_superuser else set()
        if folders is None:
            folders = cls.objects.order_by()
            # Avoid decoding private rules for anonymous suggestions and exports.
            # The tree walk below still prunes hidden branches of public rows.
            if public and not allowed and not (member and member.is_superuser):
                folders = folders.filter(permissions=PERMISSIONS_PUBLIC)
        children, by_id = {}, {folder.pk: folder for folder in folders}
        shared_roots = {}
        for folder in folders:
            # Prune the branch before building breadcrumbs and child counts.
            # A public child cannot disclose another member's private parent.
            if public and folder.permissions != PERMISSIONS_PUBLIC:
                if member is None or not ((member.is_staff and member.is_superuser) or folder.pk in allowed):
                    continue
            # A direct grant can start below a hidden ancestor. Keep it as a
            # candidate root until we know whether a visible path reaches it.
            if folder.parent_id and (
                (public and folder.pk in allowed and folder.parent_id not in allowed) or (not public and folder.parent_id not in by_id)
            ):
                shared_roots[folder.pk] = folder
            children.setdefault(folder.parent_id, []).append(folder)
        for siblings in children.values():
            siblings.sort(key=lambda f: (f.position, f.name, str(f.pk)))
        ordered = []
        pending = [(folder, 0) for folder in reversed(children.get(None, []))]
        while pending or shared_roots:
            if pending:
                folder, level = pending.pop()
                shared_roots.pop(folder.pk, None)
            else:
                from copy import copy

                # Hide the parent ID in sidebar markup and breadcrumbs without
                # changing the real relationship used by the rule compiler.
                pk, root = shared_roots.popitem()
                folder = by_id[pk] = copy(root)
                folder.parent_id = None
                level = 0
            folder.level = level
            folder.path_label = f"{by_id[folder.parent_id].path_label} / {folder.name}" if folder.parent_id else folder.name
            if path_pattern is None or path_pattern.search(folder.path_label):
                ordered.append(folder)
            pending.extend((child, level + 1) for child in reversed(children.get(folder.pk, [])))
        for folder in ordered:
            folder.has_children = bool(children.get(folder.pk))
        return ordered

    @classmethod
    def path_choices(cls, folders=None):
        """Native select labels in tree order; callers retain their eligibility rules.

        Pass an already-loaded tree (or filtered subset) to avoid another query.
        Compute the tree before filtering so excluded parents remain in labels.
        """
        return [(folder.pk, folder.path_label) for folder in (cls.tree() if folders is None else folders)]

    @classmethod
    def ancestor_map(cls, folders, *, visible=None):
        by_id = {folder.pk: folder for folder in folders}
        pending = {folder.parent_id for folder in by_id.values() if folder.parent_id} - by_id.keys()
        while pending:
            ancestors = (visible if visible is not None else cls.objects).only("name", "parent").in_bulk(pending)
            by_id.update(ancestors)
            pending = {folder.parent_id for folder in ancestors.values() if folder.parent_id} - by_id.keys()
        return by_id

    def path_parts(self, by_id):
        path, seen, folder = [], set(), self
        while folder and folder.pk not in seen:
            seen.add(folder.pk)
            path.append(folder.name)
            folder = by_id.get(folder.parent_id)
        return list(reversed(path))

    @classmethod
    def picker_choices(cls, folders, *, visible=None):
        folders = list(folders)
        by_id = cls.ancestor_map(folders, visible=visible)
        return [{"id": str(folder.pk), "name": " / ".join(folder.path_parts(by_id))} for folder in folders]

    def to_json(self):
        parent_id = self.parent_id if getattr(self, "parent_visible", True) else None
        return {
            "type": "Folder",
            "id": str(self.pk),
            "name": self.name,
            "parent_id": str(parent_id) if parent_id else None,
            "parent_name": self.parent.name if parent_id else None,
            "created_by_id": self.created_by_id,
            "created_by_username": self.created_by.get_username() if self.created_by is not None else None,
            "position": self.position,
            "rules": self.rules,
            "is_smart": self.is_smart,
            "is_container": self.is_container,
        }

    def validate_deletion(self):
        conflicts = type(self).objects.filter(parent=None, name__in=self.children.values("name")).exclude(pk=self.pk)
        if conflicts.exists():
            raise ValidationError("Rename or move child folders that already have a name at the top level.")
        for folder in type(self).objects.exclude(pk=self.pk).filter(rules__isnull=False):
            # JSON null can pass the SQL IS NOT NULL filter.
            if folder.rules is None:
                continue
            pending = [folder.rules]
            while pending:
                rule = pending.pop()
                if rule.get("field") == "folder" and str(rule.get("value")).replace("-", "") == str(self.pk):
                    raise ValidationError(f"Update the rules in {folder.name} before deleting this folder.")
                pending.extend(rule.get("rules", []))

    def delete(self, *args, **kwargs):
        self.validate_deletion()
        self.move_snapshots(Snapshot.objects.filter(folder=self), None)
        while ids := list(Crawl.objects.filter(folder=self).values_list("pk", flat=True)[:500]):
            Crawl.objects.filter(pk__in=ids).update(folder=None)
        self.children.update(parent=None)
        from django.apps import apps

        if apps.is_installed("archivebox.importers"):
            self.importer_sources.update(folder=None)
        return super().delete(*args, **kwargs)

    @classmethod
    def subtree_ids(cls, folder_id):
        pending = {compact_uuid(folder_id)}
        result = set()
        while pending:
            result.update(pending)
            pending = set(cls.objects.filter(parent_id__in=pending).values_list("pk", flat=True)) - result
        return result


class SnapshotMigrationError(RuntimeError):
    """Raised when a snapshot filesystem migration fails validation."""


class UngroupedSubquery(models.Subquery):
    """Scalar subquery that should not be copied into the outer GROUP BY."""

    def get_group_by_cols(self):
        return []


class TagQuerySet(PagedQuerySet):
    def update(self, **kwargs):
        from archivebox.api.webhook_membership import track_membership

        with track_membership(lambda: Snapshot.objects.filter(tags__in=self).values_list("pk", flat=True)):
            return super().update(**kwargs)


class Tag(ModelWithURLs):
    created_by_id: int | None
    num_snapshots: int
    emoji: str = "🏷️"
    objects = TagQuerySet.as_manager()
    # Keep AutoField for compatibility with main branch migrations
    # Don't use UUIDField here - requires complex FK transformation
    id = models.AutoField(primary_key=True, serialize=False, verbose_name="ID")
    created_by = models.ForeignKey(
        get_user_model(),
        on_delete=models.CASCADE,
        default=get_or_create_system_user_pk,
        null=True,
        related_name="tag_set",
    )
    created_at = models.DateTimeField(default=timezone.now, db_index=True, null=True)
    modified_at = models.DateTimeField(auto_now=True)
    name = models.CharField(unique=True, blank=False, max_length=100)

    @classmethod
    def normalize_name(cls, name: str) -> str:
        """Normalize a tag name to the exact canonical form persisted by Tag.save()."""
        if name is None or name == "":
            return ""
        return htmldecode(sanitize_html_text(name)).strip()

    @classmethod
    def get_or_create_by_name(cls, name: str, *, defaults: Mapping[str, Any] | None = None) -> tuple["Tag", bool]:
        stored_name = cls.normalize_name(name)
        if not stored_name:
            raise ValueError("Tag name is required")

        def find() -> "Tag | None":
            # Saving cuts a name to the column length, but SQLite collections
            # may still hold longer names from earlier bulk imports.
            max_length = cast(models.CharField, cls._meta.get_field("name")).max_length
            for candidate in dict.fromkeys((stored_name, stored_name[:max_length])):
                # Older imports may have saved several spellings: prefer the exact one.
                matches = cls.objects.filter(name__iexact=candidate).order_by("pk")
                if tag := min(matches, key=lambda tag: tag.name != candidate, default=None):
                    return tag
            return None

        if tag := find():
            return tag, False
        try:
            # Preserve incoming spelling for Tag.save() so single-pass
            # sanitization/decoding matches stored_name without double-stripping.
            # Roll back a concurrent duplicate to a savepoint before the
            # lookup below, keeping the caller's PostgreSQL transaction usable.
            with transaction.atomic() if transaction.get_connection().in_atomic_block else nullcontext():
                return cls.objects.create(name=name, **(defaults or {})), True
        except IntegrityError:
            tag = find()
            if tag is None:
                raise
            return tag, False

    snapshot_set: "RelatedManager[Snapshot]"

    class Meta(ModelWithURLs.Meta):
        app_label = "core"
        verbose_name = "Tag"
        verbose_name_plural = "Tags"

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        if update_fields is None or "name" in update_fields:
            self.name = self.normalize_name(self.name)
        super().save(*args, **kwargs)

    @property
    def slug(self) -> str:
        """ASCII-safe slugified form of the tag name (derived, not stored)."""
        return slugify(self.name or "") or "tag"

    @property
    def api_url(self) -> str:
        return str(reverse_lazy("api-1:get_tag", args=[self.id]))

    def to_json(self) -> dict:
        """
        Convert Tag model instance to a JSON-serializable dict.
        """
        from archivebox.config import VERSION

        return {
            "type": "Tag",
            "schema_version": VERSION,
            "id": str(self.id),
            "name": self.name,
        }

    @staticmethod
    def from_json(record: dict[str, Any], overrides: dict[str, Any] | None = None):
        """
        Create/update Tag from JSON dict.

        Args:
            record: JSON dict with 'name' field
            overrides: Optional dict with 'snapshot' to auto-attach tag

        Returns:
            Tag instance or None
        """
        name = record.get("name")
        if not name:
            return None

        tag, _ = Tag.get_or_create_by_name(name)

        # Auto-attach to snapshot if in overrides
        if overrides and "snapshot" in overrides and tag:
            overrides["snapshot"].add_tag_ids([tag.pk])

        return tag


class SnapshotTag(models.Model):
    tag_id: int
    id = models.AutoField(primary_key=True)
    snapshot = models.ForeignKey("Snapshot", db_column="snapshot_id", on_delete=models.CASCADE, to_field="id")
    tag = models.ForeignKey(Tag, db_column="tag_id", on_delete=models.CASCADE, to_field="id")

    class Meta:
        app_label = "core"
        db_table = "core_snapshot_tags"
        unique_together: ClassVar[list[tuple[str, str]]] = [("snapshot", "tag")]

    @classmethod
    def remove_links(cls, links, tag_ids, *, snapshot=None) -> int:
        """Delete SnapshotTag links and dispatch events for rows the delete changed."""
        from django.db.models.sql import DeleteQuery

        from archivebox.api.webhook_events import action_in_progress, emit_snapshot_tag_events, snapshot_tag_rules

        if action_in_progress() or not snapshot_tag_rules("UNTAGGED", tag_ids).exists():
            return links._raw_delete(links.db)

        # A concurrent removal may win after a separate read of these links.
        compiler = links.query.chain(DeleteQuery).get_compiler(using=links.db)
        sql, params = compiler.as_sql()
        quote = compiler.connection.ops.quote_name
        columns = ", ".join(quote(cast(models.Field, cls._meta.get_field(name)).column) for name in ("snapshot", "tag"))
        with compiler.connection.cursor() as cursor:
            cursor.execute(f"{sql} RETURNING {columns}", params)
            removed = cursor.fetchall()

        removed_by_snapshot = {}
        for snapshot_id, tag_id in removed:
            removed_by_snapshot.setdefault(compact_uuid(snapshot_id), []).append(tag_id)
        snapshots = {snapshot.pk: snapshot} if snapshot else Snapshot.objects.in_bulk(removed_by_snapshot)
        for snapshot_id, item in snapshots.items():
            if snapshot_id in removed_by_snapshot:
                emit_snapshot_tag_events(item, "UNTAGGED", removed_by_snapshot[snapshot_id])
        return len(removed)


class SnapshotQuerySet(PagedQuerySet):
    """Custom QuerySet for Snapshot model with export methods that persist through .filter() etc."""

    search_partial: bool

    def with_snapshot_paths(self):
        # Checkpoint names include the full output path, including the crawl
        # owner's username. Load its components together without the crawl body.
        return self.select_related("crawl__created_by").only(
            "id",
            "url",
            "fs_version",
            "bookmarked_at",
            "modified_at",
            "downloaded_at",
            "timestamp",
            "created_at",
            "crawl__created_by__username",
        )

    def in_folder(self, folder_id, *, folders=None):
        from archivebox.core.smart_folders import RuleQuery

        compiler = RuleQuery(folders, scope=self)
        folder_id = compact_uuid(folder_id)
        queryset = self.filter(compiler.folder(folder_id))
        folder = compiler.folders.get(str(folder_id))
        if folder and folder.is_smart:
            queryset = queryset.order_by(*compiler.ordering(folder))
        setattr(queryset.query, "_folder_selection", folder_id)
        return queryset

    def update(self, **kwargs):
        from archivebox.api.webhook_membership import track_membership

        with track_membership(lambda: self.values_list("pk", flat=True)):
            if "owner" in kwargs or "owner_id" in kwargs:
                from archivebox.workers.archive_jobs import queue_owner_changes

                with transaction.atomic(using=self.db):
                    queue_owner_changes(self, "owner", kwargs.get("owner", kwargs.get("owner_id")))
                    return super().update(**kwargs)
            return super().update(**kwargs)

    def bulk_update(self, objs, fields, *args, **kwargs):
        from archivebox.api.webhook_membership import track_membership

        objs = list(objs)
        # Django bypasses save() for bulk edits, including permission
        # changes propagated from a parent crawl.
        if "config" in fields or "url" in fields:
            with resolve_public_targets():
                for obj in objs:
                    if obj.ensure_permissions_config() and "config" not in fields:
                        fields = [*fields, "config"]
        with track_membership(lambda: [obj.pk for obj in objs]):
            return super().bulk_update(objs, fields, *args, **kwargs)

    def request_delete(self, *, bulk=False, marker_text=None) -> int:
        from archivebox.storage.cleanup import deletion_marker, write_deletion_marker

        # Store the original request with the existing durable queue transition.
        # No per-snapshot queries, new tables or disk writes for bulk actions.
        when = timezone.now()
        text = marker_text or deletion_marker(when)
        queued = self.exclude(status=self.model.DELETING_STATE)
        single = [] if bulk else list(queued.select_related("crawl__created_by")[:2])
        if connections[self.db].vendor == "postgresql":
            config = models.Func(
                F("config"),
                Value("{_DELETED_AT}"),
                Value(text, output_field=models.JSONField()),
                function="jsonb_set",
                output_field=models.JSONField(),
            )
        else:
            config = models.Func(F("config"), Value("$._DELETED_AT"), Value(text), function="json_set", output_field=models.JSONField())
        count = queued.update(status=self.model.DELETING_STATE, retry_at=RETRY_AT_MAX, modified_at=when, config=config)
        if count == 1 and len(single) == 1:
            # on_commit runs inline in autocommit and only after the outer
            # transaction releases its locks otherwise. Cleanup can retry I/O.
            snapshot = single[0]
            transaction.on_commit(
                lambda: write_deletion_marker(snapshot.get_storage_path_for_version(snapshot._fs_current_version()), text),
                using=self.db,
                robust=True,
            )
        return count

    def delete(self):
        # Finish the SELECT before filesystem work, so no read cursor or SQLite
        # transaction is held while deleting remote archive payloads.
        snapshots = list(self.select_related("crawl__created_by"))
        total = 0
        counts = {}
        for snapshot in snapshots:
            deleted, details = snapshot.delete(using=self.db)
            total += deleted
            for label, count in details.items():
                counts[label] = counts.get(label, 0) + count
        return total, counts

    def bulk_create(self, objs, *args, **kwargs):
        from archivebox.api.webhook_membership import track_membership
        from archivebox.core.permissions import PERMISSIONS_PUBLIC, PERMISSIONS_VALUES
        from archivebox.misc.db import truncate_overlong_charfields

        objs = list(objs)
        with track_membership(lambda: [obj.pk for obj in objs]):
            # Inherit from the stored crawl, not a possibly stale related object.
            # Read each shared permission once without loading whole crawl rows.
            crawl_ids = {
                compact_uuid(obj.crawl_id)
                for obj in objs
                if isinstance(obj, self.model)
                and obj.crawl_id
                and str((obj.config or {}).get("PERMISSIONS") or "").strip().lower() not in PERMISSIONS_VALUES
            }
            crawl_permissions_by_id = {}
            if crawl_ids:
                self._for_write = True
                db = self.db
                batch_size = connections[db].features.max_query_params or len(crawl_ids)
                for batch in batched(crawl_ids, batch_size):
                    crawl_permissions_by_id.update(
                        (crawl_id, permissions or PERMISSIONS_PUBLIC)
                        for crawl_id, permissions in Crawl.objects.using(db)
                        .filter(pk__in=batch)
                        .order_by()
                        .values_list("pk", "permissions")
                    )

            with resolve_public_targets():
                for obj in objs:
                    if isinstance(obj, self.model):
                        obj.ensure_permissions_config(crawl_permissions=crawl_permissions_by_id.get(compact_uuid(obj.crawl_id)))
                        # bulk_create bypasses pre_save, so clamp CharFields here too
                        # (e.g. page titles) to stay within postgres VARCHAR limits.
                        truncate_overlong_charfields(obj)
            return super().bulk_create(objs, *args, **kwargs)

    # =========================================================================
    # Filtering Methods
    # =========================================================================

    @staticmethod
    def domain_q(pattern: str) -> Q:
        """Match complete HTTP(S) hosts and ports; *.example.com includes the apex."""
        matching = Q(pk__in=[])
        for value in str(pattern or "").split(","):
            value = value.strip()
            if not value:
                continue
            wildcard = value.startswith("*.")
            value = value[2:] if wildcard else value
            try:
                parsed = urlparse(value if "://" in value else "//" + value)
                raw_host = (parsed.hostname or "").rstrip(".")
                host = raw_host.encode("idna").decode("ascii").lower()
                port = parsed.port
            except (UnicodeError, ValueError) as error:
                raise ValueError("Enter a domain, optionally prefixed by *. or separated by commas.") from error
            if (
                not host
                or ((parsed.username is not None or parsed.password is not None) and (wildcard or parsed.scheme))
                or parsed.path not in {"", "/"}
                or parsed.query
                or parsed.fragment
                or ".." in host
            ):
                raise ValueError("Domain filters accept hostnames, not URL paths or credentials.")
            if parsed.scheme not in {"", "http", "https"} or not re.fullmatch(r"[\w.:-]+", host):
                raise ValueError("Enter an HTTP(S) domain.")
            spellings = [host, raw_host]
            try:
                spellings.append(host.encode("ascii").decode("idna"))
            except UnicodeError:
                pass
            authority_query = Q()
            if parsed.username is not None:
                # Keep the indexed host/port restriction, then match literal
                # credentials. Regex escaping prevents a menu scope widening.
                authority_query = Q(url__regex=r"^[hH][tT][tT][pP][sS]?://" + re.escape(parsed.netloc) + r"(?:[/?#]|$)")
            for spelling in dict.fromkeys(spellings):
                key = domain_key(spelling, port)
                matching |= Q(reversed_domain=key) & authority_query
                if wildcard and ":" not in host:
                    # A bytewise range over the dot separator selects only
                    # descendants and uses the same index as equality.
                    matching |= Q(reversed_domain__gte=f"{key}.", reversed_domain__lt=f"{key}/")
        return matching

    def filter_by_domain(self, pattern: str) -> "SnapshotQuerySet":
        return self.filter(self.domain_q(pattern))

    def filter(self, *args, **kwargs):
        domain = kwargs.pop("domain", None)
        queryset = super().filter(*args, **kwargs)
        return queryset.filter_by_domain(domain) if domain is not None else queryset

    def _domain_key_candidates(self, needle=""):
        from django.db import connections

        candidates = self.filter(reversed_domain__gt="")
        if needle.isascii() and needle and connections[self.db].vendor == "sqlite":
            # SQLite stores IDNA labels in ASCII. A displayed substring must
            # share a label fragment with the indexed key.
            fragment = max(re.split(r"[.:]", needle), key=len)
            if fragment:
                candidates = candidates.filter(reversed_domain__contains=fragment)
        return candidates

    def _distinct_domain_keys(self, descending=False):
        return self.order_by("-reversed_domain" if descending else "reversed_domain").values_list("reversed_domain", flat=True).distinct()

    def domain_choices_page(self, search, limit, cursor=None, *, descending=False):
        """Page over distinct host keys, carrying open subdomain ranges forward."""
        from archivebox.core.domain_grouping import domain_key, domain_search_term, domains_with_nested_suffixes, group_domain_key

        needle = domain_search_term(search)
        after, saved = cursor or ("", [])
        open_groups = dict(saved)
        choices = {}
        latest = after
        keys = self._domain_key_candidates(needle)
        previous_keys = {"reversed_domain__gte" if descending else "reversed_domain__lte": after}
        seek = after
        while True:
            page = keys.filter(**{"reversed_domain__lt" if descending else "reversed_domain__gt": seek}) if seek else keys
            batch = list(page._distinct_domain_keys(descending)[: limit + 1])
            skip_to = None
            for key in batch:
                if skip_to and (key > skip_to if descending else key < skip_to):
                    continue
                seek = key
                domain, scope = group_domain_key(key)
                prefix = None
                if scope.startswith("*."):
                    parts = urlparse("//" + scope[2:])
                    if not parts.hostname:
                        raise ValueError(f"Missing domain in scope {scope!r}")
                    prefix = domain_key(parts.hostname, parts.port)
                    # Jump only within the dotted child range. A sibling such
                    # as example-other.com sorts between example.com and its
                    # subdomains and must still be visited. Nested PSL entries
                    # (e.g. s3.amazonaws.com) may introduce different groups.
                    if key.startswith(prefix + ".") and parts.hostname not in domains_with_nested_suffixes():
                        skip_to = seek = prefix + ("." if descending else "/")
                if domain in choices or domain in open_groups or needle not in domain.casefold():
                    continue
                # PostgreSQL keeps raw IDN spellings in its derived column.
                # Check the indexed range for an equivalent group already paged.
                if (
                    after
                    and "xn--" in domain
                    and any(
                        group_domain_key(prior)[0] == domain
                        for prior in self.filter_by_domain(scope).filter(**previous_keys)._distinct_domain_keys()
                    )
                ):
                    continue
                if len(choices) == limit:
                    remaining = [[name, end] for name, end in open_groups.items() if (end < latest if descending else end > latest)]
                    return choices, [latest, remaining]
                choices[domain] = (scope, key)
                latest = key
                if prefix is not None:
                    open_groups[domain] = prefix + ("" if descending else "/")
            if len(batch) < limit + 1:
                return choices, None

    def domain_children_page(self, parent, *, sort="domain", cursor=None, limit=50):
        """Page exact authorities inside an existing domain scope."""
        from django.db.models import Count, Max, Min
        from django.db.models.functions import Concat, Replace, StrIndex, Substr
        from archivebox.core.domain_grouping import domain_key_from_url, group_domain_key

        key = domain_key_from_url("https://" + parent)
        if not key or group_domain_key(key)[0] != parent:
            raise ValueError("Invalid parent domain")
        scope = group_domain_key(key)[1]
        # SQL string functions work on both databases. Only the expanded
        # parent's indexed scope is examined, and paths never become children.
        urls = Substr("url", StrIndex("url", Value("://")) + 3)
        separated = Concat(Replace(Replace(urls, Value("?"), Value("/")), Value("#"), Value("/")), Value("/"))
        authority = Substr(separated, 1, StrIndex(separated, Value("/")) - 1)
        snapshots = self.filter_by_domain(scope).order_by()
        if snapshots.query.distinct:
            # Django relation filters can join one capture more than once.
            # Deduplicate captures before summing sizes or counting children.
            snapshots = self.model.objects.using(self.db).filter(pk__in=snapshots.values("pk")).order_by()
        # Ordinary hosts include authenticated captures, just like domain_q.
        # Credential-qualified rows are additional, narrower action scopes.
        hosts = snapshots.annotate(
            authority=models.Func("reversed_domain", function="archivebox_domain_authority", output_field=models.TextField()),
        )
        credentials = snapshots.filter(url__contains="@").annotate(authority=authority).filter(authority__contains="@")
        metrics = {
            "count": Count("pk"),
            "size": Sum("output_size"),
            "personas": Count("crawl__persona_id", distinct=True),
            "newest": Max("created_at"),
            "oldest": Min("created_at"),
        }
        field = sort.lstrip("-")
        descending = sort.startswith("-")

        def page(rows):
            rows = rows.exclude(authority=parent).values("authority").annotate(metric=metrics.get(field, Count("pk")))
            if cursor:
                boundary = datetime.fromisoformat(cursor[0]) if field in {"newest", "oldest"} else cursor[0]
                if field == "domain":
                    rows = rows.filter(**{"authority__lt" if descending else "authority__gt": boundary})
                else:
                    rows = rows.filter(
                        Q(**{"metric__lt" if descending else "metric__gt": boundary}) | Q(metric=boundary, authority__gt=cursor[1]),
                    )
            return rows

        rows = page(hosts).union(page(credentials))
        rows = list(
            rows.order_by(
                ("-authority" if descending else "authority") if field == "domain" else ("-metric" if descending else "metric"),
                "authority",
            )[: limit + 1],
        )
        next_key = None
        if len(rows) > limit:
            last = rows[limit - 1]
            metric = last["metric"]
            next_key = (
                [last["authority"]]
                if field == "domain"
                else [metric.isoformat() if isinstance(metric, datetime) else metric, last["authority"]]
            )
        return {row["authority"]: (row["authority"], domain_key_from_url("https://" + row["authority"])) for row in rows[:limit]}, next_key

    def domain_representative_ids(self, keys):
        """Fetch one capture per displayed group with bounded index lookups."""
        from django.db import connections
        from django.db.models.expressions import RawSQL
        from archivebox.core.domain_grouping import domain_authority_from_key

        keys = tuple(dict.fromkeys(keys))
        if not keys:
            return {}
        snapshots = self.order_by().values("pk")
        representative = snapshots.filter(reversed_domain=RawSQL("domain_page.reversed_domain", ()))[:1]
        homepage = snapshots.filter(url__in=[RawSQL("domain_page.https_url", ()), RawSQL("domain_page.http_url", ())])[:1]
        homepage_sql, homepage_params = homepage.query.get_compiler(using=self.db).as_sql()
        representative_sql, representative_params = representative.query.get_compiler(using=self.db).as_sql()
        values = ", ".join("(%s, %s, %s)" for _ in keys)
        page_params = []
        for key in keys:
            authority = domain_authority_from_key(key)
            page_params.extend((key, f"https://{authority}/", f"http://{authority}/"))
        with connections[self.db].cursor() as cursor:
            cursor.execute(
                f"WITH domain_page(reversed_domain, https_url, http_url) AS (VALUES {values}) "
                f"SELECT reversed_domain, COALESCE(({homepage_sql}), ({representative_sql})) FROM domain_page",
                (*page_params, *homepage_params, *representative_params),
            )
            return {key: compact_uuid(snapshot_id) for key, snapshot_id in cursor.fetchall() if snapshot_id is not None}

    def filter_by_domain_search(self, term: str):
        """Find snapshots whose displayed domain group contains the search term."""
        from django.db import connections
        from django.db.models.expressions import RawSQL
        from archivebox.core.domain_grouping import domain_search_term, group_domain_key

        needle = domain_search_term(term)
        candidates = self._domain_key_candidates(needle)
        if not needle:
            return candidates
        keys = candidates._distinct_domain_keys()
        if connections[self.db].vendor == "sqlite":
            # Evaluate the public-suffix grouping once per indexed hostname,
            # even when one host contains millions of snapshots.
            sql, params = keys.query.get_compiler(using=self.db).as_sql()
            matching = RawSQL(
                f"SELECT reversed_domain FROM ({sql}) AS domain_keys WHERE instr(archivebox_domain_label(reversed_domain), %s) > 0",
                (*params, needle),
                output_field=models.TextField(),
            )
        else:
            matching = [key for key in keys.iterator(chunk_size=1000) if needle in group_domain_key(key)[0].casefold()]
        return self.filter(reversed_domain__in=matching)

    def domain_rule_q(self, lookup, value):
        # A complete leading label becomes a trailing label in the stored
        # key, even with a port. Partial labels still need the authority.
        if lookup == "istartswith" and re.fullmatch(r"(?:[a-zA-Z0-9_-]+\.)+", value):
            return Q(reversed_domain__iendswith="." + ".".join(reversed(value[:-1].split("."))))
        if lookup in {"exact", "in"}:
            query = Q(pk__in=[])
            for host in value if lookup == "in" else [value]:
                # Smart folder equality is a literal host, not a wildcard or a list.
                if host.startswith("*.") or "," in host:
                    continue
                try:
                    query |= self.domain_q(host)
                except ValueError:
                    continue
            return query
        authority = models.Func("reversed_domain", function="archivebox_domain_authority", output_field=models.TextField())
        comparison = {
            "icontains": models.lookups.IContains,
            "istartswith": models.lookups.IStartsWith,
            "iendswith": models.lookups.IEndsWith,
        }[lookup]
        return Q(comparison(authority, value))

    _domain_summary_fields = ("pk", "url", "reversed_domain", "created_at", "output_size", "crawl__persona_id")

    def domain_page_summary(self, choices, *, per_group_limit=64, children=False) -> list[dict]:
        """Summarize only a bounded number of captures per visible domain."""
        from django.db import connections

        if not choices:
            return []
        alias = self.db
        fragments, parameters = [], []
        compiler = None
        for name, (scope, key) in choices.items():
            try:
                captures = self.filter_by_domain(scope)
            except ValueError:
                # Historical URLs can have hosts outside the domain filter syntax.
                captures = self.filter(reversed_domain=key)
            sample = (
                captures.order_by()
                .annotate(_page_domain=Value(name, output_field=models.TextField()))
                .values_list("_page_domain", *self._domain_summary_fields[:-1], "crawl_id")[: per_group_limit + 1]
            )
            compiler = sample.query.get_compiler(using=alias)
            sql, params = compiler.as_sql()
            fragments.append(f"SELECT * FROM ({sql}) AS domain_sample")
            parameters.extend(params)

        # No ORDER BY or DISTINCT inside the limited probes. Either can force a
        # whole-group scan before the database is able to apply LIMIT.
        assert compiler is not None
        converters = compiler.get_converters([expression for expression, _, _ in compiler.select])
        samples = {name: [] for name in choices}
        with connections[alias].cursor() as cursor:
            cursor.execute(" UNION ALL ".join(fragments), parameters)
            for name, *capture in compiler.apply_converters(cursor, converters):
                samples[name].append(capture)

        # Joining Crawl inside the probes can make SQLite start from Crawl and
        # scan snapshots in crawl order. Load personas after the domain index
        # has selected the bounded set of captures.
        crawl_ids = {capture[-1] for captures in samples.values() for capture in captures}
        personas = dict(Crawl.objects.using(alias).filter(pk__in=crawl_ids).values_list("pk", "persona_id"))
        summaries = {}
        for name, captures in samples.items():
            unique = {capture[0]: (*capture[:-1], personas.get(capture[-1])) for capture in captures[:per_group_limit]}
            for row in self._summarize_domain_rows(unique.values(), domain_scope=(name, choices[name][0]) if children else None):
                if row["domain"] == name:
                    row["totals_limited"] = len(captures) > per_group_limit
                    summaries[name] = row

        # A public suffix nested within the scope can fill its sample without
        # including the displayed group. Retain the representative we saw.
        missing = {name for name, captures in samples.items() if captures and name not in summaries}
        if missing:
            representatives = self.domain_representative_ids(choices[name][1] for name in missing)
            rows = self.filter(pk__in=representatives.values()).order_by().values_list(*self._domain_summary_fields).distinct()
            for row in self._summarize_domain_rows(rows):
                name = row["domain"]
                if name in missing:
                    row["totals_limited"] = len(samples[name]) > per_group_limit
                    summaries[name] = row
        return [summaries[name] for name in choices if name in summaries]

    def domain_summary(self, *, domain_scope=None) -> list[dict]:
        """Aggregate narrow metadata in bounded primary-key batches.

        Parsing the URL expression in three SQL aggregates/window sorts made
        every ordering of the domains page repeat several full-table sorts.
        Only domain-sized state is retained here, never Snapshot models or their
        output manifests, and each batch releases its read cursor before parsing.
        """
        # Keep filters on this query so pk > last seeks directly into its index.
        # A self-IN subquery made SQLite enumerate the whole ID index again for
        # every page. DISTINCT still deduplicates matching tag/folder joins.
        snapshots = self.filter(reversed_domain__gt="")
        metadata = snapshots.order_by("pk").values_list(*self._domain_summary_fields).distinct()

        def iter_metadata():
            last = None
            while batch := list((metadata.filter(pk__gt=last) if last is not None else metadata)[:1000]):
                yield from batch
                if len(batch) < 1000:
                    break
                last = batch[-1][0]

        return self._summarize_domain_rows(iter_metadata(), domain_scope=domain_scope)

    @staticmethod
    def _summarize_domain_rows(metadata, *, domain_scope=None) -> list[dict]:
        from archivebox.core.domain_grouping import group_domain_key

        rows, hosts, personas, root_ranks = {}, {}, {}, {}
        for snapshot_id, url, key, created, size, persona in metadata:
            if key not in hosts:
                hosts[key] = domain_scope or group_domain_key(key)
            domain, scope = hosts[key]
            if domain not in rows:
                rows[domain] = {
                    "domain": domain,
                    "scope": scope,
                    "snapshot_count": 0,
                    "total_size": 0,
                    "oldest_at": created,
                    "newest_at": created,
                    "oldest_id": snapshot_id,
                    "newest_id": snapshot_id,
                    "root_id": snapshot_id,
                }
            row = rows[domain]
            row["snapshot_count"] += 1
            row["total_size"] += size or 0
            if persona is not None:
                personas.setdefault(domain, set()).add(persona)
            if (created, snapshot_id) < (row["oldest_at"], row["oldest_id"]):
                row["oldest_at"], row["oldest_id"] = created, snapshot_id
            if (created, snapshot_id) > (row["newest_at"], row["newest_id"]):
                row["newest_at"], row["newest_id"] = created, snapshot_id
            path = urlsplit(url).path
            depth = path.count("/") - int(path.endswith("/"))
            rank = (-depth, created, snapshot_id)
            if domain not in root_ranks or rank > root_ranks[domain]:
                root_ranks[domain] = rank
                row["root_id"] = snapshot_id
        for domain, row in rows.items():
            row["persona_ids"] = tuple(sorted(personas.get(domain, ())))
            row["persona_count"] = len(row["persona_ids"])
        return sorted(rows.values(), key=lambda row: row["domain"])

    FILTER_TYPES: ClassVar[dict[str, Any]] = {
        "exact": lambda pattern: models.Q(url=pattern),
        "substring": lambda pattern: models.Q(url__icontains=pattern),
        "regex": lambda pattern: models.Q(url__iregex=pattern),
        "domain": lambda pattern: SnapshotQuerySet.domain_q(pattern),
        "tag": lambda pattern: models.Q(tags__name=pattern),
        "timestamp": lambda pattern: models.Q(timestamp=pattern),
    }
    FILTER_TYPE_CHOICES = tuple(FILTER_TYPES)
    FILTER_ARG_KEYS = (
        "after",
        "before",
        "filter_type",
        "filter_patterns",
        "status",
        "url__icontains",
        "url__istartswith",
        "tag",
        "crawl_id",
        "folder_id",
        "limit",
        "sort",
        "search",
    )
    SPECIAL_FILTER_ARG_KEYS = frozenset({"filter_patterns", "filter_type", "query", "search", "tag", "before", "after", "limit", "sort"})

    def filter_by_patterns(self, patterns: list[str], filter_type: str = "exact") -> "SnapshotQuerySet":
        """Filter snapshots by URL patterns using specified filter type"""
        from archivebox.misc.logging import stderr

        q_filter = models.Q()
        for pattern in patterns:
            try:
                q_filter = q_filter | self.FILTER_TYPES[filter_type](pattern)
            except KeyError:
                stderr()
                stderr(f"[X] Got invalid pattern for --filter-type={filter_type}:", color="red")
                stderr(f"    {pattern}")
                raise SystemExit(2)
        return self.filter(q_filter)

    def search(self, **kwargs) -> "SnapshotQuerySet":

        from archivebox.search.query import apply_snapshot_filters, apply_snapshot_search

        queryset = self
        filter_patterns = tuple(str(pattern) for pattern in kwargs.get("filter_patterns") or ())
        filter_type = kwargs.get("filter_type") or "substring"
        query = kwargs.get("query")
        if isinstance(query, (list, tuple)):
            query = " ".join(str(part) for part in query)
        query = (query or (" ".join(filter_patterns) if kwargs.get("search") or filter_type == "query" else "")).strip()

        field_names = {field.name for field in self.model._meta.get_fields()}
        field_names.update(field.attname for field in self.model._meta.fields)
        field_filters = {
            key: value
            for key, value in kwargs.items()
            if value is not None and key not in self.SPECIAL_FILTER_ARG_KEYS and key.split("__", 1)[0] in field_names
        }
        folder_id = field_filters.pop("folder_id", None)
        queryset = cast(
            SnapshotQuerySet,
            apply_snapshot_filters(
                queryset,
                folder_id=folder_id,
                status=field_filters.pop("status", None),
                domain=kwargs.get("domain"),
                archive_state=kwargs.get("archive_state"),
                size=kwargs.get("size"),
                archiveresult_status=kwargs.get("archiveresult_status"),
            ),
        )
        if field_filters:
            queryset = queryset.filter(**field_filters)
        if kwargs.get("tag"):
            queryset = queryset.filter(tags__name__iexact=kwargs["tag"])
        if kwargs.get("before") is not None:
            queryset = queryset.filter(bookmarked_at__lt=datetime.fromtimestamp(float(kwargs["before"]), tz=UTC))
        if kwargs.get("after") is not None:
            queryset = queryset.filter(bookmarked_at__gt=datetime.fromtimestamp(float(kwargs["after"]), tz=UTC))

        partial = False
        if query:
            queryset = cast(
                SnapshotQuerySet,
                apply_snapshot_search(
                    queryset,
                    query,
                    search_mode=kwargs.get("search"),
                    ordering=("-created_at",) if not kwargs.get("sort") else None,
                    max_results=kwargs.get("limit"),
                    skip_backend_when_metadata_satisfies_limit=True,
                    include_metadata_for_forced_backend=True,
                ),
            )
            partial = getattr(queryset, "search_partial", False)
        elif filter_patterns:
            queryset = queryset.filter_by_patterns(list(filter_patterns), filter_type)

        if kwargs.get("sort"):
            queryset = queryset.order_by(kwargs["sort"])
        elif not queryset.query.order_by:
            queryset = queryset.order_by("-created_at")

        limit = kwargs.get("limit")
        if limit is not None and limit > 0:
            queryset = queryset[:limit]

        queryset.search_partial = partial
        return queryset

    # =========================================================================
    # Export Methods
    # =========================================================================

    def to_json(self, with_headers: bool = False) -> str:
        """Generate JSON index from snapshots"""
        import sys
        from datetime import datetime

        from archivebox.config import VERSION

        config = get_config()

        MAIN_INDEX_HEADER = (
            {
                "info": "This is an index of site data archived by ArchiveBox: The self-hosted web archive.",
                "schema": "archivebox.index.json",
                "copyright_info": config.FOOTER_INFO,
                "meta": {
                    "project": "ArchiveBox",
                    "version": VERSION,
                    "git_sha": VERSION,
                    "website": "https://ArchiveBox.io",
                    "docs": "https://github.com/ArchiveBox/ArchiveBox/wiki",
                    "source": "https://github.com/ArchiveBox/ArchiveBox",
                    "issues": "https://github.com/ArchiveBox/ArchiveBox/issues",
                    "dependencies": {},
                },
            }
            if with_headers
            else {}
        )

        snapshots = self.select_related("folder", "crawl__created_by", "crawl__persona")
        snapshot_dicts = [s.to_dict(extended=True, static_export=True) for s in snapshots.iterator(chunk_size=500)]

        if with_headers:
            output = {
                **MAIN_INDEX_HEADER,
                "num_links": len(snapshot_dicts),
                "updated": datetime.now(UTC),
                "last_run_cmd": sys.argv,
                "links": snapshot_dicts,
            }
        else:
            output = snapshot_dicts
        return to_json(output, indent=4, sort_keys=True)

    def to_csv(self, cols: list[str] | None = None, header: bool = True, separator: str = ",", ljust: int = 0) -> str:
        """Generate CSV output from snapshots"""
        cols = cols or ["timestamp", "is_archived", "url"]
        header_str = separator.join(col.ljust(ljust) for col in cols) if header else ""
        row_strs = (s.to_csv(cols=cols, ljust=ljust, separator=separator) for s in self.iterator(chunk_size=500))
        return "\n".join((header_str, *row_strs))

    def to_html(
        self,
        with_headers: bool = True,
        *,
        out_dir: Path | None = None,
        preview_paths: dict | None = None,
        player_files: dict | None = None,
        snapshot_order=None,
        public_only=False,
    ) -> str:
        """Generate main index HTML from snapshots"""
        from datetime import datetime

        from django.template.loader import render_to_string

        from archivebox.config import VERSION
        from archivebox.config.version import get_COMMIT_HASH
        from archivebox.plugins.discovery import get_snapshot_role_names

        config = get_config()

        export_root = Path(out_dir) if out_dir is not None else CONSTANTS.DATA_DIR
        from archivebox.core.templatetags.core_tags import write_static_ui_assets

        write_static_ui_assets(export_root)
        template = "static_index.html" if with_headers else "minimal_index.html"
        snapshot_list = list(self.iterator(chunk_size=500))
        if public_only:
            # Both the HTML and portable manifest read these temporary instances.
            # A public child can still have a private parent.
            folders = {folder.pk for folder in Folder.tree(public=True)}
            for snapshot in snapshot_list:
                if snapshot.folder_id not in folders:
                    snapshot.folder_id = None
        if snapshot_order is not None:
            positions = {snapshot_id: index for index, snapshot_id in enumerate(snapshot_order)}
            snapshot_list.sort(key=lambda snapshot: positions[snapshot.pk])
        exported_ids = {str(item.pk) for item in snapshot_list}
        list_icon_plugins = set(get_snapshot_role_names("list_icon"))
        manifest_records = []
        card_paths = {}
        for snapshot in snapshot_list:
            # Unarchived snapshots still need an export destination before discovery.
            output_dir = export_root / snapshot.static_archive_path
            output_dir.mkdir(parents=True, exist_ok=True)
            # The list icon is part of the portable export too; an incomplete
            # hash manifest must not hide a file that is still on disk.
            outputs = snapshot.discover_outputs(include_filesystem_fallback=True, filesystem_index={})
            snapshot._public_list_icon_paths = [
                str(output.get("path") or "") for output in outputs if output.get("name") in list_icon_plugins
            ]
            paths = snapshot.write_html_details(
                out_dir=output_dir,
                export_root=export_root if out_dir is not None else None,
                exported_ids=exported_ids,
                preview_paths=(preview_paths or {}).get(str(snapshot.pk), {}),
                player_files=(player_files or {}).get(snapshot.pk),
            )
            card_paths.update(paths)
            if with_headers:
                # Use the same portable schema as the JSON export. Rendering
                # above has already populated result-count caches, archive_size
                # reuses the sealed output_size field, and tags are prefetched.
                manifest_records.append(snapshot.to_dict(extended=True, static_export=True))

        if with_headers:
            manifest = "".join(f"{to_json(record, indent=None, sort_keys=True)}\n" for record in manifest_records)
            atomic_write(str(export_root / CONSTANTS.JSONL_INDEX_FILENAME), manifest)

        return render_to_string(
            template,
            {
                "version": VERSION,
                "git_sha": get_COMMIT_HASH() or VERSION,
                "num_links": str(len(snapshot_list)),
                "date_updated": datetime.now(UTC).strftime("%Y-%m-%d"),
                "time_updated": datetime.now(UTC).strftime("%Y-%m-%d %H:%M"),
                "links": snapshot_list,
                "FOOTER_INFO": config.FOOTER_INFO,
                "STATIC_EXPORT": True,
                "STATIC_EXPORT_DIR": export_root,
                "STATIC_EXPORT_ROOT": export_root,
                "STATIC_CARD_PATHS": card_paths,
            },
        )


class SnapshotManager(models.Manager.from_queryset(SnapshotQuerySet)):  # ty: ignore[unsupported-base]
    """Manager for Snapshot model - uses SnapshotQuerySet for chainable methods"""

    if TYPE_CHECKING:
        # Django forwards the public SnapshotQuerySet methods to this manager.
        def in_folder(self, folder_id, *, folders=None) -> SnapshotQuerySet: ...
        def filter_by_domain(self, pattern: str) -> SnapshotQuerySet: ...
        def filter_by_patterns(self, patterns: list[str], filter_type: str = "exact") -> SnapshotQuerySet: ...
        def domain_children_page(self, parent, *, sort="domain", cursor=None, limit=50) -> tuple: ...
        def domain_rule_q(self, lookup, value) -> Q: ...
        def domain_q(self, pattern: str) -> Q: ...
        def domain_summary(self, *, domain_scope=None) -> list[dict]: ...
        def filter(self, *args, **kwargs) -> SnapshotQuerySet: ...
        def all(self) -> SnapshotQuerySet: ...

    def get_queryset(self) -> SnapshotQuerySet:
        # Don't prefetch by default - it causes "too many open files" during bulk operations
        # Views/templates can add .prefetch_related('tags', 'archiveresult_set') where needed
        return cast(SnapshotQuerySet, super().get_queryset())

    # =========================================================================
    # Import Methods
    # =========================================================================

    def remove(self, atomic: bool = False) -> tuple:
        """Remove snapshots from the database"""
        from django.db import transaction

        if atomic:
            with transaction.atomic():
                return self.get_queryset().delete()
        return self.get_queryset().delete()


class Snapshot(ModelWithDeleteAfter, ModelWithOutputDir, ModelWithConfig, ModelWithNotes, ModelWithHealthStats, ModelWithQueue):
    emoji: str = "📄"
    BROWSER_EXTENSION_UPLOAD_HOOK_NAME = "on_Snapshot__archivebox_browser_extension_upload"
    DELETING_STATE = "deleting"
    owner_id: int | None

    if TYPE_CHECKING:
        @classmethod
        def settled(cls, *, include_retries=False) -> SnapshotQuerySet: ...

    id = CompactUUIDField(primary_key=True, default=uuid7, editable=False, unique=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    modified_at = models.DateTimeField(auto_now=True)

    # Stored as a variable-length TextField so short URLs don't reserve space and very long
    # URLs (up to MAX_URL_LENGTH chars, enforced in save()) are supported, while keeping a
    # normal index so exact, prefix, and substring lookups all stay fast.
    url = models.TextField(db_index=True)  # URLs can appear in multiple crawls
    reversed_domain = models.GeneratedField(
        expression=ReversedDomain("url"),
        output_field=ReversedDomainField(),
        db_persist=True,
    )
    timestamp = models.CharField(max_length=32, unique=True, db_index=True, editable=False)
    bookmarked_at = models.DateTimeField(default=timezone.now, db_index=True)
    crawl = models.ForeignKey["Crawl", "Crawl"](Crawl, on_delete=models.CASCADE, null=False, related_name="snapshot_set", db_index=True)
    parent_snapshot = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="child_snapshots",
        db_index=True,
        help_text="Parent snapshot that discovered this URL (for recursive crawling)",
    )

    title = models.CharField(max_length=512, null=True, blank=True, db_index=True)
    downloaded_at = models.DateTimeField(default=None, null=True, editable=False, db_index=True, blank=True)
    depth = models.PositiveSmallIntegerField(default=0, db_index=True)  # 0 for root snapshot, 1+ for discovered URLs
    fs_version = models.CharField(
        max_length=10,
        # New captures write the current layout directly. Legacy imports pass
        # their saved version explicitly; an old default makes fresh captures
        # look unmigrated and adds remote filesystem probes to every read.
        default="0.9.5",
        db_index=True,
        help_text='Filesystem version of this snapshot (e.g., "0.7.0", "0.8.0", "0.9.4").',
    )
    retry_at = ModelWithQueue.RetryAtField(default=timezone.now)
    status = ModelWithQueue.StatusField(
        choices=[*ModelWithQueue.StatusChoices.choices, (DELETING_STATE, "Deleting")],
        default=ModelWithQueue.StatusChoices.QUEUED,
    )
    config = models.JSONField(default=dict, null=False, blank=False, editable=True)
    permissions = models.GeneratedField(
        expression=Coalesce(KT("config__PERMISSIONS"), Value("private"), output_field=models.CharField(max_length=16)),
        output_field=models.CharField(max_length=16, null=False),
        db_persist=True,
        db_index=True,
        editable=False,
    )
    output_size = models.BigIntegerField(
        default=0,
        db_index=True,
        editable=False,
        help_text="Total bytes of all ArchiveResult output files",
    )
    notes = models.TextField(blank=True, null=False, default="")
    # output_dir is computed via @cached_property from fs_version and get_storage_path_for_version()

    # Transfers preserve the original creator and archived files.
    owner = models.ForeignKey(get_user_model(), on_delete=models.PROTECT, null=True, blank=True, related_name="+", editable=False)
    shared_with = models.ManyToManyField(settings.AUTH_USER_MODEL, blank=True, related_name="+", editable=False)
    editors = models.ManyToManyField(settings.AUTH_USER_MODEL, blank=True, related_name="+", editable=False)
    folder = models.ForeignKey(Folder, null=True, blank=True, on_delete=models.SET_NULL, related_name="snapshots")

    tags = models.ManyToManyField(Tag, blank=True, through=SnapshotTag, related_name="snapshot_set", through_fields=("snapshot", "tag"))

    state_field_name = "status"
    retry_at_field_name = "retry_at"
    StatusChoices = ModelWithQueue.StatusChoices
    INITIAL_STATE = StatusChoices.QUEUED
    ACTIVE_STATE = StatusChoices.STARTED
    FINAL_STATES = (StatusChoices.SEALED,)
    FINAL_OR_ACTIVE_STATES = (*FINAL_STATES, ACTIVE_STATE)
    active_state = StatusChoices.STARTED
    delete_after_final_statuses = (StatusChoices.SEALED,)
    RUNNABLE_STATES = (StatusChoices.QUEUED, StatusChoices.STARTED)
    OPEN_STATES = (*RUNNABLE_STATES, StatusChoices.PAUSED)

    crawl_id: uuid.UUID
    parent_snapshot_id: uuid.UUID | None
    _prefetched_objects_cache: dict[str, Any]
    _imported_tag_names: list[str]
    _imported_dates: dict[str, datetime | None]

    objects = SnapshotManager()
    archiveresult_set: "RelatedManager[ArchiveResult]"

    def add_tag_ids(self, tag_ids: Iterable[int | str], *, emit_relationship: bool = True) -> None:
        from archivebox.api.webhook_membership import track_membership

        with track_membership([self.pk]):
            tag_ids = [tag_id for tag_id in dict.fromkeys(tag_ids) if tag_id]
            added = []
            in_transaction = transaction.get_connection().in_atomic_block
            for tag_id in tag_ids:
                try:
                    # Roll back just this insert on a duplicate in a caller's transaction.
                    with transaction.atomic() if in_transaction else nullcontext():
                        SnapshotTag(snapshot_id=self.pk, tag_id=tag_id).save(force_insert=True)
                    added.append(tag_id)
                except IntegrityError:
                    # Only the unique (snapshot, tag) conflict is idempotent. Do
                    # not hide foreign-key or other integrity failures.
                    if SnapshotTag.objects.filter(snapshot_id=self.pk, tag_id=tag_id).exists():
                        continue
                    raise
            if added:
                # Through-table writes bypass Django's related manager signals.
                # Use the existing webhook serializer/task handler, which delivers
                # after commit and observes the complete resulting tag set.
                from archivebox.api.webhook_events import emit_relationship_event, emit_snapshot_tag_events

                emit_snapshot_tag_events(self, "TAGGED", added)
                if emit_relationship:
                    emit_relationship_event(self, "M2M_ADD", "tags")

    def remove_tag_ids(self, tag_ids: Iterable[int | str]) -> int:
        from archivebox.api.webhook_events import emit_relationship_event
        from archivebox.api.webhook_membership import track_membership

        with track_membership([self.pk]):
            tag_ids = [tag_id for tag_id in dict.fromkeys(tag_ids) if tag_id]
            if not tag_ids:
                return 0
            links = SnapshotTag.objects.filter(snapshot_id=self.pk, tag_id__in=tag_ids)
            deleted = SnapshotTag.remove_links(links, tag_ids, snapshot=self)
            if deleted:
                emit_relationship_event(self, "M2M_REMOVE", "tags")
            return deleted

    class Meta(
        ModelWithDeleteAfter.Meta,
        ModelWithOutputDir.Meta,
        ModelWithConfig.Meta,
        ModelWithNotes.Meta,
        ModelWithHealthStats.Meta,
        ModelWithQueue.Meta,
    ):
        app_label = "core"
        verbose_name = "Snapshot"
        verbose_name_plural = "Snapshots"
        # NEVER add new composite indexes when existing indexes can be combined
        # or queried smartly to get reasonable performance. Each additional
        # index costs storage and writes; measure query changes first. Exact
        # display totals are not always needed (see public-page lookahead).
        indexes = [
            models.Index(UUIDSuffix("id"), name="snapshot_uuid_suffix_idx"),
            models.Index(fields=["reversed_domain"], name="snapshot_reversed_domain_idx"),
            models.Index(fields=["-bookmarked_at", "-created_at"], name="snapshot_public_order_idx"),
            models.Index(fields=["folder", "permissions", "-bookmarked_at", "-created_at"], name="snapshot_folder_public_idx"),
            models.Index(fields=["crawl", "status", "modified_at"], name="snapshot_progress_idx"),
            # Cross-crawl incremental API polls must seek into their time window,
            # not read every historical row with the requested status.
            models.Index(fields=["status", "modified_at"], name="snapshot_status_modified_idx"),
        ]
        constraints = [
            # Allow same URL in different crawls, but not duplicates within same crawl
            models.UniqueConstraint(fields=["url", "crawl"], name="unique_url_per_crawl"),
            # Global timestamp uniqueness for 1:1 symlink mapping
            models.UniqueConstraint(fields=["timestamp"], name="unique_timestamp"),
        ]

    def __str__(self):
        return f"[{self.id}] {self.url[:64]}"

    def settled_capture(self, *, unchanged=False):
        # Publication is tied to the capture attempt, even if the title
        # was edited afterwards. Moving a directory also requires the exact
        # revision and original username that produced the paths.
        eligible = type(self).settled().filter(
            pk=self.pk, crawl_id=self.crawl_id, crawl__created_by_id=self.crawl.created_by_id,
            fs_version=self.fs_version, downloaded_at=self.downloaded_at,
        )
        if unchanged:
            return eligible.filter(modified_at=self.modified_at, crawl__created_by__username=self.created_by.username)
        return eligible.filter(modified_at=self.modified_at) if self.downloaded_at is None else eligible

    def local_upload_results(self, prefix, *, other_processes=None):
        """Identify the machine for index.jsonl and the capture processes for individual paths."""
        from django.db.models import Q
        from django.db.models.functions import Coalesce
        from archivebox.config.constants import CONSTANTS
        from archivebox.machine.models import Process
        from archivebox.storage.cleanup import destination
        from archivebox.storage.models import File

        # An abandoned attempt can retain one result (e.g. a PDF) while its
        # screenshots were superseded. Only the last runner before sealing can
        # publish the tree. Late hooks do not transfer ownership of the manifest.
        local = Process.current().machine_id
        hooks = self.process_set.filter(parent__isnull=False).filter(
            Q(machine_id=local) | Q(machine__config___ARCHIVE_STORAGE_WORKER=destination()),
        )
        # The hook's env vars inherit the runner's Crawl.config. Order by
        # that attempt even if a superseded process finished out of order.
        sealed = self.downloaded_at or self.modified_at
        attempt = Coalesce("config_set__parent__created_at", "created_at")
        writers = list(hooks.order_by(attempt.desc(), "-pk").values_list("pk", "machine_id", "created_at"))
        publisher = next((machine for _, machine, created in writers if created <= sealed), None)
        if other_processes is not None:
            other_processes.update(pk for pk, machine, _ in writers if machine != local)
        if publisher is None or publisher == local:
            return None
        if not File.objects.filter(snapshot=self, path=prefix + CONSTANTS.JSONL_INDEX_FILENAME).exists():
            return set()
        return {pk for pk, machine, _ in writers if machine == local}

    @property
    def output_dir_candidates(self) -> tuple[Path, ...]:
        # Peer jobs are queued in the delete transaction. Only the target
        # machine can resolve its own legacy layout and crawl links.
        paths = [*self.storage_path_candidates(), CONSTANTS.ARCHIVE_DIR / self.timestamp]
        if self.crawl_id:
            domain_dir = self.crawl.output_dir / CONSTANTS.SNAPSHOTS_DIR_NAME / self.extract_domain_from_url(self.url)
            paths.extend((domain_dir / compact_uuid(self.id).hex, domain_dir / str(uuid.UUID(str(self.id)))))
        return tuple(dict.fromkeys(paths))

    def output_paths_for_delete(self) -> tuple[Path, ...]:
        return tuple(dict.fromkeys((Path(self.output_dir), *self.output_dir_candidates)))

    @classmethod
    def delete_output_paths(cls, paths, *, marker_text=None) -> None:
        from django.db import connection
        from archivebox.storage.cleanup import DELETED_AT, deletion_marker, write_deletion_marker

        if not connection.get_autocommit():
            raise RuntimeError("Snapshot filesystem deletion must run outside a database transaction")
        # With remote storage this is only a cache. The storage deletion
        # job owns the persistent marker on that backend.
        if "archive_remote" in settings.STORAGES:
            return super().delete_output_paths(paths)
        paths = set(cls.validate_output_paths_for_delete(paths))
        for path in tuple(paths):
            # Includes cascade cleanup (on_commit) and peer cleanup. Only an
            # actual snapshot directory can publish a deletion, never a link,
            # individual file, plugin directory or timestamp alias.
            if not path.is_relative_to(CONSTANTS.USERS_DIR):
                continue
            parts = path.relative_to(CONSTANTS.USERS_DIR).parts
            if len(parts) != 5 or parts[1] != CONSTANTS.SNAPSHOTS_DIR_NAME or not re.fullmatch("[0-9a-f]{32}", path.name):
                continue
            # A queued bulk deletion still needs its marker if a sync client
            # has evicted this directory. Peer cache cleanup has no request
            # text and must never recreate a missing directory.
            if path.is_symlink() or (not path.is_dir() and (not marker_text or path.exists())):
                continue
            write_deletion_marker(path, marker_text or deletion_marker())
            # Leave the marker continuously visible, even during a retry.
            paths.remove(path)
            super().delete_output_paths(child for child in path.iterdir() if child.name != DELETED_AT)
            if list(path.iterdir()) != [path / DELETED_AT]:
                raise OSError(f"Snapshot changed during deletion: {path}")
        super().delete_output_paths(paths)

    def delete(self, using=None, keep_parents=False):
        from django.db import connections

        using = using or self._state.db or "default"
        if connections[using].in_atomic_block:
            raise RuntimeError("Snapshot filesystem deletion must run outside a database transaction")
        # A queued row is already durable. Rewriting modified_at here would
        # turn every failed filesystem attempt into a fresh deletion request.
        from archivebox.storage.cleanup import deletion_marker

        if self.status != self.DELETING_STATE:
            type(self).objects.get_queryset().using(using).filter(pk=self.pk).request_delete()
            self.refresh_from_db(using=using, fields=["status", "modified_at", "config"])
        marker_text = self.config.get("_DELETED_AT") or deletion_marker(self.modified_at)
        from archivebox.machine.models import Process

        process_ids = self.archiveresult_set.filter(process__status=Process.StatusChoices.RUNNING).values_list("process_id", flat=True)
        for process in list(Process.objects.using(using).filter(pk__in=process_ids)):
            process.kill_tree()
            if process.is_running:
                raise OSError(f"Snapshot output writer is still running: {process.pk}")
        paths = self.output_paths_for_delete()
        self.delete_output_paths(paths, marker_text=marker_text)
        # Cascaded ArchiveResults share this directory. Their normal post-commit
        # cleanup would repeat filesystem work and update an already-deleted row.
        from archivebox.misc.db import sqlite_immediate_transaction_mode
        from archivebox.storage.cleanup import delete_snapshot_files

        removed = delete_snapshot_files(self, using, marker=marker_text)
        self._output_files_deleted = True
        # Signals read before the first UPDATE. Reserve SQLite's writer
        # only after filesystem work and the bounded File batches finish.
        with sqlite_immediate_transaction_mode(using):
            total, counts = super().delete(using=using, keep_parents=keep_parents)
        if removed:
            counts["storage.File"] = counts.get("storage.File", 0) + removed
        return total + removed, counts

    @classmethod
    def pending_maintenance(cls):
        from archivebox.crawls.locks import owned_crawl_ids

        # Sealed snapshots may need index.jsonl even at the current version.
        # An older layout can need migration before capture, but a maintenance
        # worker must never take a live crawl or start a queued download.
        return (
            cls.objects.filter(retry_at__lte=timezone.now())
            .filter(Q(status=cls.StatusChoices.SEALED) | ~Q(fs_version=cls._fs_current_version()))
            .exclude(crawl_id__in=owned_crawl_ids())
            .order_by("retry_at", "created_at")
        )

    @classmethod
    def pending_deletions(cls, requested_after=None):
        rows = cls.objects.filter(status=cls.DELETING_STATE)
        if requested_after is not None:
            rows = rows.filter(modified_at__gt=requested_after)
        return rows

    @classmethod
    def delete_requested(cls, *, batch_size=100, drain: bool = False, requested_after: datetime | None = None):
        from archivebox.crawls.locks import crawl_lifecycle_lock, owned_crawl_ids

        # Finish the bounded read before touching files: even an open SELECT
        # cursor can hold a SQLite read lock for the duration of slow cleanup.
        queryset = cls.pending_deletions(requested_after).select_related("crawl__created_by").order_by("pk")
        queryset = queryset.exclude(crawl_id__in=owned_crawl_ids())
        # The daemon's existing filesystem job can drain successive pages.
        # Keyset iteration advances past failed rows, attempting each only once.
        pending = queryset.paged_iterator(chunk_size=batch_size) if drain else list(queryset[:batch_size])
        from archivebox.workers.archive_jobs import (
            advance_archive_progress,
            archive_progress,
            clear_archive_progress,
            pending_account_deletion,
        )
        from collections import Counter
        from contextlib import suppress
        from django.db import DatabaseError
        from time import monotonic

        # Account cleanup uses this same queue. Attribute only successful
        # removals, batching with the existing once-per-second report. Normal
        # snapshot deletions need no extra queries or cache writes.
        accounts = Counter()

        def report_accounts():
            for user_id, count in accounts.items():
                with suppress(DatabaseError):
                    if job := pending_account_deletion(user_id, queryset.db):
                        advance_archive_progress(job, count)
            accounts.clear()

        # Count once, only after finding work. Throttle progress on large
        # deletions independently of how fast the backing storage responds.
        counts = dict(done=0, total=0)
        report_at = 0.0
        for snapshot in pending:
            try:
                # A peer may already be stopping writers or deleting the
                # same objects. Recheck the request after admission.
                with crawl_lifecycle_lock(str(snapshot.crawl_id), blocking=False) as claimed:
                    if claimed and cls.objects.filter(pk=snapshot.pk, status=cls.DELETING_STATE).exists():
                        if monotonic() >= report_at:
                            # Waiting for another writer is not deletion work.
                            # Count the queue once, regardless of page size.
                            if not counts["total"]:
                                counts["total"] = cls.pending_deletions().count()
                            report_accounts()
                            archive_progress(
                                cls.DELETING_STATE,
                                counts,
                                detail=cls.extract_domain_from_url(snapshot.url),
                            )
                            report_at = monotonic() + 1
                        owner = snapshot.owner or snapshot.crawl.created_by
                        snapshot.delete()
                        counts["done"] += 1
                        if not owner.is_active:
                            accounts[owner.pk] += 1
            except (OSError, ValueError):
                logging.getLogger(__name__).exception("Snapshot %s file deletion failed; keeping its database row", snapshot.pk)
        if counts["total"]:
            report_accounts()
            if counts["done"] < counts["total"]:
                archive_progress(cls.DELETING_STATE, counts, queued=True)
            else:
                clear_archive_progress(cls.DELETING_STATE)

    @classmethod
    def crawl_count_subquery(cls, *, status: str | None = None, outer_ref: str = "pk") -> QuerySet:
        """Return a scalar subquery counting Snapshots for one outer Crawl."""
        qs = cls.objects.filter(crawl_id=models.OuterRef(outer_ref))
        if status is not None:
            qs = qs.filter(status=status)
        return qs.order_by().values("crawl_id").annotate(count=models.Count("pk")).values("count")

    @classmethod
    def crawl_count_expr(cls, *, status: str | None = None, outer_ref: str = "pk"):
        # Use scalar subqueries for sortable Crawl admin counters: SQLite can
        # probe the (crawl_id, status, modified_at) index per Crawl row instead
        # of joining/grouping all visible Snapshot rows.
        return Coalesce(
            models.Subquery(cls.crawl_count_subquery(status=status, outer_ref=outer_ref), output_field=models.IntegerField()),
            models.Value(0),
        )

    @classmethod
    def crawl_total_and_status_counts(cls, crawl_ids: Iterable[Any], *, status: str, queryset=None) -> dict[str, dict[str, Any]]:
        """Return Snapshot counts keyed by Crawl ID, with the first creation time
        and total output size that Crawl.limit_stop_reason() checks."""
        crawl_ids = list(crawl_ids)
        if not crawl_ids:
            return {}
        return {
            str(row["crawl_id"]): {
                "total": row["total"],
                "status": row["status_count"],
                "first_created_at": row["first_created_at"],
                "output_size": row["output_size"] or 0,
            }
            for row in (queryset if queryset is not None else cls.objects)
            .filter(crawl_id__in=crawl_ids)
            .values("crawl_id")
            .annotate(
                total=models.Count("pk"),
                status_count=models.Count("pk", filter=Q(status=status)),
                first_created_at=models.Min("created_at"),
                output_size=models.Sum("output_size"),
            )
        }

    def update_and_requeue(self, **kwargs) -> bool:
        """
        Update this Snapshot through the shared retry_at ownership path.

        Any non-final Snapshot work means the parent Crawl must also be visible
        to the runner. Keep that invariant here so CLI/admin callers do not
        hand-edit the parent Crawl state every time they retry a hook.
        """
        updated = super().update_and_requeue(**kwargs)
        if not updated:
            return False

        next_status = kwargs.get("status", self.status)
        if next_status not in (self.StatusChoices.QUEUED, self.StatusChoices.STARTED) or not self.crawl_id:
            return True

        crawl = self.crawl
        crawl_status = crawl.StatusChoices.STARTED if crawl.status == crawl.StatusChoices.STARTED else crawl.StatusChoices.QUEUED
        crawl.update_and_requeue(
            status=crawl_status,
            retry_at=kwargs.get("retry_at") or timezone.now(),
        )
        return True

    def queue_for_extraction(self, *, when=None) -> bool:
        """Queue this Snapshot for the runner using the normal state path."""
        return self.update_and_requeue(
            status=self.StatusChoices.QUEUED,
            retry_at=when or timezone.now(),
        )

    def retry_tag_ids(self, explicit, plugins=None):
        from archivebox.plugins.discovery import get_plugin_apps

        # Each capture owns its outcomes. Respect explicit crawl tags and
        # leave classifications alone when rerunning an unrelated plugin.
        names = {
            tag.casefold()
            for plugin, app in get_plugin_apps().items()
            if plugins is None or plugin in plugins
            for tag in getattr(app, "RETRY_TAGS", ())
        }
        names.difference_update(tag.casefold() for tag in explicit)
        if not names:
            return []
        return [pk for pk, name in self.tags.values_list("pk", "name") if name.casefold() in names]

    def clear_retry_tags(self, plugins=None):
        if ids := self.retry_tag_ids(self.crawl.parse_tag_names(self.crawl.tags_str or ""), plugins):
            self.remove_tag_ids(ids)

    def schedule_plugin_run(self, plugins: Iterable[str], *, when=None) -> bool:
        """Persist one snapshot-scoped plugin request until abx-dl completes it."""
        plugin_names = sorted({name.strip() for name in plugins if name.strip()})
        if not plugin_names:
            return False
        retry_at = when or timezone.now()
        for _attempt in range(8):
            current = type(self).objects.select_related("crawl").get(pk=self.pk)
            pending_plugins = {str(name).strip() for name in (current.config or {}).get("RETRY_PLUGINS", []) if str(name).strip()}
            config = {**(current.config or {}), "RETRY_PLUGINS": sorted(pending_plugins | set(plugin_names))}
            updated = (
                type(self)
                .objects.filter(
                    pk=self.pk,
                    config=current.config,
                    status=current.status,
                    retry_at=current.retry_at,
                )
                .update(
                    config=config,
                    status=self.StatusChoices.QUEUED,
                    downloaded_at=None,
                    retry_at=retry_at,
                    modified_at=timezone.now(),
                )
            )
            if updated:
                crawl = current.crawl
                break
        else:
            raise RuntimeError(f"Snapshot {self.pk} changed repeatedly while scheduling plugins")

        self.refresh_from_db()
        if self.crawl_id:
            self.clear_retry_tags(plugin_names)
            crawl_status = crawl.StatusChoices.STARTED if crawl.status == crawl.StatusChoices.STARTED else crawl.StatusChoices.QUEUED
            crawl.update_and_requeue(status=crawl_status, retry_at=retry_at)
        return True

    def pause(self, *, save: bool = True) -> bool:
        return super().pause(save=save)

    def resume(self, *, when: datetime | None = None, save: bool = True) -> bool:
        """Compatibility action: queue a fresh capture, rerunning all selected hooks.

        Previous ArchiveResults remain history until overwritten by the new
        attempt; they never act as checkpoints for continuing an interrupted one.
        """
        # Imported bookmarks can belong to a sealed historical crawl. Wake
        # its runner for this URL only, leaving the other imports untouched.
        if save and self.is_paused and self.crawl.status == Crawl.StatusChoices.SEALED:
            return self.queue_for_extraction(when=when)
        return super().resume(when=when, save=save)

    def restore_paused_scheduler_marker(self) -> None:
        """
        Restore the indefinite scheduler marker owned by the PAUSED lifecycle.
        """
        type(self).objects.filter(
            pk=self.pk,
            status=self.StatusChoices.PAUSED,
        ).update(
            retry_at=RETRY_AT_MAX,
            modified_at=timezone.now(),
        )
        self.status = self.StatusChoices.PAUSED
        self.retry_at = RETRY_AT_MAX

    @staticmethod
    def _has_capture_files(directory: Path, *, remote=None) -> bool:
        # A bookmark can have generated indexes before any extractor ran.
        # Keep arbitrary payloads, including files with no matching plugin.
        generated = {CONSTANTS.JSON_INDEX_FILENAME, CONSTANTS.JSONL_INDEX_FILENAME, CONSTANTS.HTML_INDEX_FILENAME, ".DS_Store"}
        if remote is not None:
            from archivebox.storage.maintenance import remote_files

            # Legacy ingestion stages only the index. Check for real remote
            # outputs before classifying a snapshot without history as paused.
            prefix = directory.name + "/"
            return any(name.removeprefix(prefix) not in generated for name, _ in remote_files(remote, prefix))
        try:
            return any(entry.name not in generated for entry in directory.iterdir())
        except FileNotFoundError:
            return False

    def pause_if_unattempted(self) -> bool:
        """Keep untouched children of a stopped crawl available for resume."""
        if self.is_paused:
            if self.retry_at != RETRY_AT_MAX:
                self.restore_paused_scheduler_marker()
            return True
        if self.status != self.StatusChoices.QUEUED or self.output_size:
            return False
        if self.downloaded_at and not self.fs_migration_needed:
            return False
        if ArchiveResult.objects.filter(snapshot_id=self.pk).exists():
            return False
        if self.fs_migration_needed:
            from archivebox.storage.inventory import snapshot_roots

            # Older imports copied the bookmark's updated time into downloaded_at.
            # Only those rows need a storage check. Ordinary queue cancellation
            # must stay independent of the archive filesystem.
            if any(self._has_capture_files(root) for root in snapshot_roots(self)):
                return False
        self.pause()
        return True

    def reconcile_parent_lifecycle(self, *, lock_seconds: int = 60) -> bool | None:
        """
        Follow parent Crawl pause/seal state before any Snapshot work runs.

        Crawl.pause()/cancel() only wake child rows. The runner claims each due
        Snapshot and lets this method perform the actual child transition, so
        cancellation stays fast and Snapshot cleanup still runs from the normal
        lifecycle owner.
        """
        parent_status = Crawl.objects.filter(id=self.crawl_id).values_list("status", flat=True).first()
        if parent_status == Crawl.StatusChoices.SEALED and self.status != self.StatusChoices.SEALED:
            if not self.claim_processing_lock(lock_seconds=lock_seconds):
                return False
            self.refresh_from_db()
            parent_status = Crawl.objects.filter(id=self.crawl_id).values_list("status", flat=True).first()
            if parent_status == Crawl.StatusChoices.SEALED and self.status != self.StatusChoices.SEALED:
                # We just claimed the child for cleanup. Its future retry_at
                # belongs to us, so there is no active runner to signal.
                if not self.pause_if_unattempted():
                    self._finalize_cancel()
            return True

        if parent_status == Crawl.StatusChoices.PAUSED and self.status not in (self.StatusChoices.PAUSED, self.StatusChoices.SEALED):
            if not self.claim_processing_lock(lock_seconds=lock_seconds):
                return False
            self.refresh_from_db()
            parent_status = Crawl.objects.filter(id=self.crawl_id).values_list("status", flat=True).first()
            if parent_status == Crawl.StatusChoices.PAUSED and self.status not in (
                self.StatusChoices.PAUSED,
                self.StatusChoices.SEALED,
            ):
                self.pause()
            return True

        return None

    def finalize_completed_upload_results(self) -> int:
        now = timezone.now()
        result_ids = []
        upload_results = (
            self.archiveresult_set.filter(
                status=ArchiveResult.StatusChoices.QUEUED,
                hook_name=self.BROWSER_EXTENSION_UPLOAD_HOOK_NAME,
                output_size__gt=0,
            )
            .exclude(output_files={})
            .only("id", "output_files")
        )
        for result in upload_results:
            if ArchiveResult.output_files_upload_complete(result.output_files or {}):
                result_ids.append(result.id)
        if not result_ids:
            return 0
        # Browser-extension uploads are already-finished external writes. If the
        # PATCH request saved files but omitted status, finalize only this
        # Snapshot's complete uploads without scanning ArchiveResult globally.
        return ArchiveResult.objects.filter(id__in=result_ids, status=ArchiveResult.StatusChoices.QUEUED).update(
            status=ArchiveResult.StatusChoices.SUCCEEDED,
            modified_at=now,
        )

    def start_processing(self) -> bool:
        """Atomically move a claimed queued Snapshot into its active lease."""
        owned_retry_at = self.retry_at
        now = timezone.now()
        lease_until = now + timedelta(seconds=ACTIVE_STATE_LEASE_SECONDS)
        updated = (
            type(self)
            .objects.filter(
                pk=self.pk,
                retry_at=owned_retry_at,
                status=self.StatusChoices.QUEUED,
            )
            .update(
                status=self.StatusChoices.STARTED,
                retry_at=lease_until,
                modified_at=now,
            )
        )
        self.refresh_from_db()
        return updated == 1

    def seal(self, *, modified_at: datetime | None = None) -> bool:
        """Project a terminal snapshot state after its lifecycle has settled.

        This method does not run cleanup. abx-dl owns that phase, including
        failed attempts; its completion projector must remain a short DB write.
        Putting filesystem work here either seals before that work finishes or
        blocks unrelated hook result writes behind a slow archive mount.
        A publisher supplies the date already written in its canonical record;
        direct terminal transitions otherwise use the current time.
        """
        if self.status == self.StatusChoices.SEALED and self.retry_at is None:
            return True
        now = modified_at or timezone.now()
        # Consume the plugin selection in the same write as the seal. A crash
        # before it must leave the entire request available to the next owner.
        owned = type(self).objects.filter(
            pk=self.pk,
            retry_at=self.retry_at,
            status=self.status,
            status__in=(*self.OPEN_STATES, self.StatusChoices.SEALED),
        )
        updates = {}
        if "RETRY_PLUGINS" in self.config:
            owned = owned.filter(config=self.config)
            updates["config"] = {key: value for key, value in self.config.items() if key != "RETRY_PLUGINS"}
        updated = owned.update(status=self.StatusChoices.SEALED, retry_at=None, modified_at=Greatest("modified_at", now), **updates)
        self.refresh_from_db()
        if updated == 1:
            from archivebox.misc.db import notify_snapshot_sealed

            notify_snapshot_sealed(self.pk)
            # The atomic state projection bypasses Model.save()/post_save.
            from signal_webhooks.handlers import webhook_handler

            webhook_handler(instance=self, method="UPDATE")
            from archivebox.api.webhook_events import emit_event

            emit_event(self, "CAPTURE_COMPLETED")
        return updated == 1

    def advance_lifecycle(self) -> bool:
        """Advance one explicit lifecycle step after the runner claims this row."""
        if self.status == self.StatusChoices.PAUSED:
            return False
        if self.status == self.StatusChoices.QUEUED:
            return bool(self.url) and self.start_processing()
        # SnapshotCompletedEvent seals completed or explicitly aborted attempts;
        # runner takeover preserves the active capture for its replacement.
        # ArchiveResult projection state never drives Snapshot completion.
        return False

    def cancel(self) -> None:
        if self.status == self.StatusChoices.SEALED:
            return
        # Close admission immediately, but keep the live lease until the
        # owner has killed its hooks and published the partial capture.
        # Cleaning up here would unlink the PID files needed to stop them,
        # and another server may not even have this snapshot on disk.
        if self.status == self.StatusChoices.STARTED and self.retry_at and self.retry_at > timezone.now():
            self.safe_update({"status": self.StatusChoices.SEALED}, extra_filter={"status": self.StatusChoices.STARTED})
            return
        self._finalize_cancel()

    def _finalize_cancel(self) -> None:
        # Explicit cancellation also accepts old, partially captured rows
        # with no active runner. Preserve their existing metadata cleanup
        # before the seal; normal execution instead does this in abx-dl's
        # cleanup phase. This removes stale archive metadata, not processes:
        # abx-dl stops its own running hooks.
        never_started = (
            self.status == self.StatusChoices.QUEUED
            and self.downloaded_at is None
            and not self.output_size
            and not self.archiveresult_set.exists()
        )
        # Untouched bulk queue entries have nothing to reconcile. In
        # particular, cancellation must not stat/glob remote archive paths.
        if not never_started:
            self.finalize_output_metadata(cancelled=True)
        self.seal()

    def get_delete_after_config_value(self):
        from archivebox.config.common import resolve_delete_after_config_value

        return resolve_delete_after_config_value(self.config, self.crawl.config)

    @classmethod
    def missing_delete_at_candidates(cls):
        return (
            cls.objects.filter(delete_at__isnull=True)
            .filter(Q(config__has_key="DELETE_AFTER") | Q(crawl__config__has_key="DELETE_AFTER"))
            .select_related("crawl")
            .only("id", "created_at", "delete_at", "config", "crawl__config")
        )

    @classmethod
    def is_archivebox_internal_url(cls, url: str, *, config: Mapping[str, Any] | Any | None = None) -> bool:
        # Compare the host browsers and hooks actually connect to: IDNA folds
        # fullwidth/Unicode spellings (ａｄｍｉｎ.…, １２７.０.０.１) to ASCII.
        parsed = urlparse(iri_to_uri((url or "").strip()))
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False

        from archivebox.core.routes_util import (
            get_admin_host,
            get_api_host,
            get_base_host,
            get_listen_host,
            get_web_host,
            split_host_port,
        )

        if config is None:
            config = get_config()
        elif isinstance(config, Mapping) and not hasattr(config, "USES_SUBDOMAIN_ROUTING"):
            config = get_config(overrides=config)
        config = cast("ArchiveBoxBaseConfig", config)
        host = parsed.hostname.lower().strip(".")
        port = str(parsed.port) if parsed.port else None
        protected_subdomains = {"admin", "web", "api"}
        protected_hosts: set[tuple[str, str | None]] = set()
        protected_roots: set[tuple[str, str | None]] = set()
        protected_local_roots: set[tuple[str, str | None]] = set()
        for host_value in (
            get_listen_host(config=config),
            get_base_host(config=config),
            get_admin_host(config=config),
            get_web_host(config=config),
            get_api_host(config=config),
        ):
            if not host_value:
                continue
            protected_host, protected_port = split_host_port(host_value)
            protected_host = protected_host.strip(".")
            if not protected_host:
                continue
            protected_hosts.add((protected_host, protected_port))
            if protected_host in {"", "0.0.0.0", "::", "127.0.0.1", "::1", "localhost"}:
                for local_alias in ("127.0.0.1", "localhost"):
                    protected_hosts.add((local_alias, protected_port))
                protected_local_roots.add(("archivebox.localhost", protected_port))
            elif protected_host == "archivebox.localhost":
                protected_local_roots.add((protected_host, protected_port))
            parts = protected_host.split(".", 1)
            if len(parts) == 2 and (parts[0] in protected_subdomains or parts[0].startswith("snap-")):
                protected_roots.add((parts[1], protected_port))
            else:
                protected_roots.add((protected_host, protected_port))

        for protected_host, protected_port in protected_hosts:
            if host == protected_host and (protected_port is None or port == protected_port):
                return True

        role_roots = protected_roots if config.USES_SUBDOMAIN_ROUTING else protected_local_roots
        for protected_root, protected_port in role_roots:
            if protected_port is not None and port != protected_port:
                continue
            if not protected_root or not host.endswith(f".{protected_root}"):
                continue
            subdomain = host[: -(len(protected_root) + 1)]
            if subdomain in protected_subdomains or subdomain.startswith("snap-"):
                return True

        return False

    @property
    def created_by(self):  # ty: ignore[incompatible-property-override]  # Ownership comes from the crawl instead of a local FK.
        """Convenience property to access the user who created this snapshot via its crawl."""
        return self.crawl.created_by

    @property
    def process_set(self):
        """Get all Process objects related to this snapshot's ArchiveResults."""
        from archivebox.machine.models import Process

        return Process.objects.filter(archiveresult__snapshot_id=self.id)

    @property
    def binary_set(self):
        """Get all Binary objects used by processes related to this snapshot."""

        return Binary.objects.filter(process_set__archiveresult__snapshot_id=self.id).distinct()

    def ensure_permissions_config(self, crawl_permissions: str | None = None) -> bool:
        from archivebox.core.permissions import PERMISSIONS_PRIVATE, PERMISSIONS_PUBLIC, PERMISSIONS_VALUES, normalize_permissions

        config = dict(self.config or {})
        permission = str(config.get("PERMISSIONS") or "").strip().lower()
        if permission not in PERMISSIONS_VALUES:
            if self.crawl_id and not crawl_permissions:
                crawl_permissions = Crawl.objects.filter(pk=self.crawl_id).values_list("permissions", flat=True).first()
            permission = normalize_permissions(crawl_permissions, default=PERMISSIONS_PUBLIC)

        # A public crawl can discover LAN URLs. Apply this after inheritance
        # and explicit overrides, before replay, search or hooks can see the row.
        if permission != PERMISSIONS_PRIVATE and not is_public_target(self.url):
            permission = PERMISSIONS_PRIVATE
        if config.get("PERMISSIONS") == permission:
            return False
        self.config = {**config, "PERMISSIONS": permission}
        return True

    def validate_url_for_archiving(self, *, config: Mapping[str, Any] | Any | None = None) -> None:
        try:
            validate_url(self.url or "")
        except ValueError as err:
            raise ValidationError({"url": str(err)}) from err

        if self.is_archivebox_internal_url(self.url, config=config):
            raise ValidationError({"url": "ArchiveBox cannot archive its own admin, web, api, or snapshot URLs."})

    def save(self, *args, inherit_crawl_tags: bool = True, **kwargs):
        from archivebox.api.webhook_membership import track_membership

        with track_membership([self.pk]):
            creating = self._state.adding
            if creating and self.folder_id is None:
                self.folder_id = Crawl.objects.filter(pk=self.crawl_id).values_list("folder_id", flat=True).first()
            update_fields = kwargs.get("update_fields")
            if self.folder_id and (creating or update_fields is None or {"folder", "folder_id"}.intersection(update_fields)):
                self.folder_id = Folder.destination(self.folder_id)
            validate_url_field = self._state.adding or update_fields is None or "url" in update_fields
            # Status and metadata updates must not trigger DNS lookups.
            if validate_url_field or (update_fields is not None and "config" in update_fields):
                if self.ensure_permissions_config() and update_fields is not None:
                    kwargs["update_fields"] = tuple(dict.fromkeys([*update_fields, "config"]))

            if validate_url_field:
                self.validate_url_for_archiving()

            if not self.bookmarked_at:
                self.bookmarked_at = self.created_at or timezone.now()
            if not self.timestamp:
                self.timestamp = str(self.bookmarked_at.timestamp())

            if self._state.adding or update_fields is None or "title" in update_fields:
                self.title = self._normalize_title_candidate(self.title, snapshot_url=self.url or "") or None
            if self._state.adding or update_fields is None or "notes" in update_fields:
                self.notes = sanitize_html_text(self.notes)

            if not creating:
                if (update_fields is None or {"owner", "owner_id"}.intersection(update_fields)) and self.owner_id:
                    from archivebox.workers.archive_jobs import queue_owner_changes

                    with transaction.atomic(using=kwargs.get("using")):
                        queue_owner_changes(type(self).objects.filter(pk=self.pk), "owner", self.owner_id)
                        super().save(*args, **kwargs)
                else:
                    super().save(*args, **kwargs)
                return

            # Copy defaults once, before callers can edit tags. A deferred callback
            # would resurrect tags cleared later in the same creation transaction.
            # Imported captures use their saved tags (even an empty set), not the
            # source crawl's defaults, which may have changed since capture time.
            tag_names = getattr(self, "_imported_tag_names", None)
            if (tag_names is not None and not tag_names) or (tag_names is None and not inherit_crawl_tags):
                super().save(*args, **kwargs)
            else:
                # Insert before reading the defaults. A concurrent edit must
                # either supply the defaults or see the snapshot it can update.
                # CREATE subscribers also see the row and its tags together.
                with transaction.atomic():
                    super().save(*args, **kwargs)
                    if tag_names is None:
                        tag_names = self.crawl.current_tag_names(for_update=True)
                    if tag_names:
                        self.save_tags(tag_names)
            vars(self).pop("_imported_tag_names", None)

    # =========================================================================
    # Filesystem Migration Methods
    # =========================================================================

    @staticmethod
    def _fs_current_version() -> str:
        """Get current ArchiveBox filesystem layout version."""
        return "0.9.5"

    _FS_TIMESTAMP_VERSION = r"^0\.[0-7]\.\d+$"
    _FS_VERSION_MIGRATION_PATHS: ClassVar[dict[str, str]] = {
        "0.7.0": "0.9.0",
        "0.8.0": "0.9.0",
        "0.8.5": "0.9.0",
        "0.9.0": "0.9.4",
        "0.9.1": "0.9.4",
        "0.9.2": "0.9.4",
        "0.9.3": "0.9.4",
        # 0.9.5: 0.9.4-era imports could store a row under its hyphenated id.
        # Bumping the layout lets lazy maintenance move those folders, so
        # request handlers can trust the DB path for every 0.9.5 row.
        "0.9.4": "0.9.5",
    }

    @property
    def fs_migration_needed(self) -> bool:
        """Check if snapshot needs filesystem migration"""
        return self.fs_version != self._fs_current_version()

    def _fs_next_version(self, version: str) -> str:
        """Get the next declared version in the filesystem migration chain."""
        return self._FS_VERSION_MIGRATION_PATHS.get(version, self._fs_current_version())

    @staticmethod
    def is_legacy_archive_dir(path: Path) -> bool:
        """Return True for old-style archive/{timestamp} snapshot directories."""
        if path.name in CONSTANTS.RESERVED_ARCHIVE_DIR_NAMES or path.name.startswith("."):
            return False
        try:
            ts_int = int(float(path.name))
        except (TypeError, ValueError, OverflowError):
            return False
        return 788918400 <= ts_int <= 2082758400

    def migrate_filesystem_to_current_version(self, source_dir: Path | None = None, config: "ArchiveBoxBaseConfig | None" = None) -> None:
        """
        Copy legacy snapshot output into the current layout and safely remove the old tree.

        The ordering is intentionally crash-safe:
        1. Copy from the legacy directory into the new directory idempotently.
        2. Verify the new directory has every old file.
        3. Convert metadata in the new directory.
        4. Remove the verified legacy source.
        5. Persist fs_version last, so an interruption remains selected by the
           indexed stale-version query and resumes naturally.

        Re-running this method also reconciles a legacy timestamp directory
        left behind when a machine stopped after the database commit but before
        the on-commit cleanup callback ran.
        """
        # Patch releases shared the same flat timestamp layout.
        current = "0.7.0" if re.fullmatch(self._FS_TIMESTAMP_VERSION, self.fs_version) else self.fs_version
        target = self._fs_current_version()
        cleanup: tuple[Path, Path] | None = None

        if (
            current != target
            and source_dir is None
            and (self.is_paused or (self.downloaded_at and self.status == self.StatusChoices.SEALED))
        ):
            from archivebox.storage.inventory import snapshot_roots

            # A peer or DB-only restore can see the row before its files. Keep
            # the old version discoverable until a node has a tree to migrate.
            if not any(path.is_dir() and not path.is_symlink() for path in snapshot_roots(self)):
                return

        if current == "0.9.4" and target == "0.9.5" and source_dir is None:
            # WHY: every row created before 0.9.5 takes this step lazily, usually
            # against remote archive storage. A canonical folder costs one
            # existence check (plus one for its crawl); only a real hyphenated
            # folder is renamed, verified, and relinked. No index rescans, and
            # result files are read only for rows whose DB metadata is missing.
            cleanup = self._fs_migrate_from_0_9_4_to_0_9_5()
            if cleanup:
                old_dir, new_dir = cleanup
                if not self._cleanup_old_migration_dir(old_dir, new_dir):
                    raise SnapshotMigrationError(f"Could not clean up verified migration directory: {old_dir}")
            self.hydrate_archiveresult_output_metadata(snapshot_dir=self.get_storage_path_for_version(target))
            self.fs_version = target
            if self.pk:
                now = timezone.now()
                type(self).objects.filter(pk=self.pk).update(fs_version=target, modified_at=now)
                self.modified_at = now
            if cleanup:
                self.reconcile_filesystem_links()
            return

        runtime_config = config or get_config()

        if current == target:
            current_dir = self.get_storage_path_for_version(target)
            legacy_dir = Path(source_dir) if source_dir else CONSTANTS.ARCHIVE_DIR / self.timestamp
            cleanup = self._fs_migrate_legacy_to_0_9_0(source_dir=legacy_dir, target_dir=current_dir)
            self.crawl.migrate_legacy_output_dir()
            if current_dir.exists():
                self.hydrate_archiveresult_output_metadata(snapshot_dir=current_dir)
            if cleanup:
                old_dir, new_dir = cleanup
                if not self._cleanup_old_migration_dir(old_dir, new_dir):
                    raise SnapshotMigrationError(f"Could not clean up verified migration directory: {old_dir}")
            self.reconcile_filesystem_links()
            return

        while current != target:
            next_ver = self._fs_next_version(current)
            migrations = {
                ("0.7.0", "0.9.0"): self._fs_migrate_from_0_7_0_to_0_9_0,
                ("0.8.0", "0.9.0"): self._fs_migrate_from_0_8_0_to_0_9_0,
                ("0.8.5", "0.9.0"): self._fs_migrate_from_0_8_0_to_0_9_0,
                ("0.9.0", "0.9.4"): self._fs_migrate_from_0_9_0_to_0_9_4,
                ("0.9.1", "0.9.4"): self._fs_migrate_from_0_9_0_to_0_9_4,
                ("0.9.2", "0.9.4"): self._fs_migrate_from_0_9_0_to_0_9_4,
                ("0.9.3", "0.9.4"): self._fs_migrate_from_0_9_0_to_0_9_4,
                ("0.9.4", "0.9.5"): self._fs_migrate_from_0_9_4_to_0_9_5,
            }

            migration = migrations.get((current, next_ver))
            if migration is None:
                raise ValueError(f"No filesystem migration path from {current} to {next_ver}")
            cleanup = migration(source_dir=source_dir, config=runtime_config) or cleanup

            current = next_ver
            self.fs_version = current
            source_dir = None

        target_dir = self.get_storage_path_for_version(target)
        if target_dir.exists():
            self.reconcile_with_index(output_dir=target_dir, update_existing_archive_results=False)
            self.hydrate_archiveresult_output_metadata(snapshot_dir=target_dir)
        if cleanup:
            old_dir, new_dir = cleanup
            if not self._cleanup_old_migration_dir(old_dir, new_dir):
                raise SnapshotMigrationError(f"Could not clean up verified migration directory: {old_dir}")

        if self.pk:
            now = timezone.now()
            type(self).objects.filter(pk=self.pk).update(fs_version=target, modified_at=now)
            self.modified_at = now
        self.reconcile_filesystem_links()

    def _fs_migrate_from_0_7_0_to_0_9_0(self, source_dir: Path | None = None, config: "ArchiveBoxBaseConfig | None" = None):
        return self._fs_migrate_legacy_to_0_9_0(source_dir=source_dir, config=config)

    def _fs_migrate_from_0_8_0_to_0_9_0(self, source_dir: Path | None = None, config: "ArchiveBoxBaseConfig | None" = None):
        return self._fs_migrate_legacy_to_0_9_0(source_dir=source_dir, config=config)

    def _fs_migrate_from_0_9_0_to_0_9_4(self, source_dir: Path | None = None, config: "ArchiveBoxBaseConfig | None" = None):
        runtime_config = config or get_config()
        target_dir = self.get_storage_path_for_version("0.9.4")
        cleanup = self._fs_migrate_legacy_to_0_9_0(source_dir=source_dir or self.output_dir, target_dir=target_dir, config=runtime_config)
        self.crawl.migrate_legacy_output_dir()
        return cleanup

    def _fs_migrate_from_0_9_4_to_0_9_5(self, source_dir: Path | None = None, config: "ArchiveBoxBaseConfig | None" = None):
        """Move a hyphenated snapshot folder and expose its crawl at the canonical path."""
        target_dir = self.get_storage_path_for_version("0.9.5")
        legacy_dir = Path(source_dir) if source_dir else target_dir.with_name(str(uuid.UUID(str(self.id))))
        cleanup = None
        # The single per-snapshot existence check; canonical rows stop here.
        if source_dir is not None or legacy_dir.is_dir():
            cleanup = self._fs_migrate_legacy_to_0_9_0(source_dir=legacy_dir, target_dir=target_dir, config=config)
        self.crawl.migrate_legacy_output_dir()
        return cleanup

    def hydrate_archiveresult_output_metadata(self, snapshot_dir: Path | None = None) -> int:
        """Populate missing ArchiveResult file metadata from existing outputs."""
        hydrated = 0
        # Files may live on slow remote storage: finish the bounded read before
        # inspecting outputs or writing their metadata back to the database.
        for result in cast(ArchiveResultQuerySet, self.archiveresult_set.filter(output_files={}).order_by("pk")).paged_iterator():
            hydrated += int(result.update_output_metadata_from_filesystem(snapshot_dir=snapshot_dir))
        return hydrated

    def _fs_migrate_legacy_to_0_9_0(
        self,
        source_dir: Path | None = None,
        target_dir: Path | None = None,
        config: "ArchiveBoxBaseConfig | None" = None,
    ):
        """
        Migrate from flat to nested structure.

        0.8.x: archive/{timestamp}/
        0.9.x: archive/users/{user}/snapshots/YYYYMMDD/{domain}/{uuid}/
        """
        import filecmp
        import shutil
        from atomicwrites import atomic_write as atomic_output
        from hashlib import sha256

        old_dir = Path(source_dir) if source_dir else self.get_storage_path_for_version("0.8.0")
        new_dir = Path(target_dir) if target_dir else self.get_storage_path_for_version("0.9.0")

        if old_dir == new_dir:
            self.convert_index_json_to_jsonl(output_dir=new_dir)
            return None

        if old_dir.is_symlink():
            try:
                points_to_target = new_dir.exists() and old_dir.resolve() == new_dir.resolve()
            except OSError:
                points_to_target = False
            if not points_to_target:
                raise SnapshotMigrationError(f"Legacy output symlink does not point to the expected target: {old_dir}")
            self.convert_index_json_to_jsonl(output_dir=new_dir)
            return (old_dir, new_dir)

        if not old_dir.exists():
            if new_dir.exists():
                self.convert_index_json_to_jsonl(output_dir=new_dir)
                return None
            return None

        if not new_dir.exists():
            new_dir.parent.mkdir(parents=True, exist_ok=True)
            try:
                old_dir.rename(new_dir)
            except OSError:
                pass
            else:
                self.convert_index_json_to_jsonl(output_dir=new_dir)
                return (old_dir, new_dir)

        def copy_file_without_overwriting(source: str, destination: str):
            destination_path = Path(destination)
            if os.path.lexists(destination_path):
                if not destination_path.is_symlink() and destination_path.is_file() and filecmp.cmp(source, destination, shallow=False):
                    return destination
                source_path = Path(source)
                if (
                    source_path.parent == old_dir
                    and source_path.name in ("index.json", "index.jsonl")
                    and destination_path.is_file()
                    and not destination_path.is_symlink()
                ):
                    return str(self._preserve_migration_metadata(source_path, destination_path))
                raise SnapshotMigrationError(f"Migration would overwrite a different output: {destination_path}")
            # Publishing a partially copied file makes an interrupted migration
            # indistinguishable from a genuine destination conflict on retry.
            # Stage outside the snapshot so killed copies cannot become captured
            # outputs, then fsync and atomically link without overwriting a file
            # that appeared concurrently. Source cleanup still verifies all bytes.
            with (
                open(source, "rb") as source_file,
                atomic_output(
                    destination,
                    mode="wb",
                    overwrite=False,
                    dir=new_dir.parent,
                    prefix=f".{self.pk.hex}.migration-{sha256(os.fsencode(destination)).hexdigest()[:16]}-",
                ) as staged,
            ):
                shutil.copyfileobj(source_file, staged, length=1024 * 1024)
                staged.flush()
                shutil.copystat(source, staged.name)
            return destination

        # copytree preserves unknown directories and symlinks. Remove only
        # already-copied identical symlinks so interrupted migrations can retry.
        for source in old_dir.rglob("*"):
            if not source.is_symlink():
                continue
            destination = new_dir / source.relative_to(old_dir)
            if destination.is_symlink() and destination.readlink() == source.readlink():
                destination.unlink()
            elif os.path.lexists(destination):
                raise SnapshotMigrationError(f"Migration would overwrite a different output: {destination}")

        shutil.copytree(
            old_dir,
            new_dir,
            copy_function=copy_file_without_overwriting,
            dirs_exist_ok=True,
            symlinks=True,
        )

        # Verify every source entry before the old tree is eligible for cleanup.
        for source in old_dir.rglob("*"):
            destination = new_dir / source.relative_to(old_dir)
            if source.is_symlink():
                copied = destination.is_symlink() and destination.readlink() == source.readlink()
            elif source.is_dir():
                copied = destination.is_dir() and not destination.is_symlink()
            elif source.is_file():
                copied = destination.is_file() and not destination.is_symlink() and filecmp.cmp(source, destination, shallow=False)
                if not copied and source.parent == old_dir and source.name in ("index.json", "index.jsonl"):
                    preserved = self._migration_metadata_path(source, new_dir)
                    copied = preserved.is_file() and not preserved.is_symlink() and filecmp.cmp(source, preserved, shallow=False)
            else:
                raise SnapshotMigrationError(f"Migration cannot safely copy special output: {source}")
            if not copied:
                raise SnapshotMigrationError(f"Migration incomplete: {source.relative_to(old_dir)}")

        # Convert index.json to index.jsonl in the new directory.
        self.convert_index_json_to_jsonl(output_dir=new_dir)

        return (old_dir, new_dir)

    @staticmethod
    def _migration_metadata_path(source: Path, new_dir: Path) -> Path:
        import hashlib

        with source.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        return new_dir / ".migration-metadata" / f"{digest}-{source.name}"

    def _validate_migration_metadata_identity(self, path: Path) -> None:
        """Check identity before reconciliation can replace the metadata fields."""
        try:
            if path.is_symlink():
                raise ValueError("Refusing symlinked snapshot metadata")
            if path.name == "index.jsonl":
                with path.open(encoding="utf-8") as source:
                    records = [json.loads(line) for line in source if line.strip()]
                snapshots = [record for record in records if isinstance(record, dict) and record.get("type") == "Snapshot"]
                if len(snapshots) != 1:
                    raise ValueError("Expected exactly one Snapshot record")
                record = snapshots[0]
            else:
                record = json.loads(path.read_text())
                if isinstance(record.get("link"), dict):
                    record = record["link"]
            same_identity = record.get("url") == self.url and str(record.get("timestamp")) == self.timestamp
            if record.get("id") is not None:
                same_identity = same_identity and str(record["id"]).replace("-", "") == str(self.pk).replace("-", "")
            if not same_identity:
                raise ValueError("Snapshot identity differs from the indexed capture")
        except (OSError, UnicodeError, ValueError, TypeError, AttributeError) as error:
            raise SnapshotMigrationError(f"Cannot merge snapshot metadata at {path}: {error}") from error

    def _preserve_migration_metadata(self, source: Path, destination: Path) -> Path:
        """Retain differing indexes only when both describe this exact capture."""
        import filecmp
        import shutil
        import tempfile

        for path in (source, destination):
            self._validate_migration_metadata_identity(path)

        source_history = self._migration_metadata_path(source, destination.parent)
        for original in (source, destination):
            preserved = self._migration_metadata_path(original, destination.parent)
            if preserved.parent.is_symlink() or preserved.is_symlink():
                raise SnapshotMigrationError(f"Refusing symlinked migration metadata history: {preserved}")
            preserved.parent.mkdir(exist_ok=True)
            if preserved.exists():
                if not preserved.is_file() or not filecmp.cmp(original, preserved, shallow=False):
                    raise SnapshotMigrationError(f"Conflicting migration metadata history: {preserved}")
                continue
            # Publish only a complete copy. A stopped writer must not leave a
            # partial file under the name used by cleanup verification.
            with tempfile.NamedTemporaryFile(prefix=".index-", suffix=".tmp", dir=preserved.parent, delete=False) as stream:
                temporary = Path(stream.name)
            try:
                shutil.copy2(original, temporary)
                if not filecmp.cmp(original, temporary, shallow=False):
                    raise SnapshotMigrationError(f"Incomplete migration metadata copy: {original}")
                os.link(temporary, preserved)
            finally:
                temporary.unlink(missing_ok=True)
        return source_history

    @staticmethod
    def _migration_trees_match(old_dir: Path, new_dir: Path) -> bool:
        """Verify every legacy entry at its destination or exact metadata-history copy."""
        import filecmp

        if old_dir.is_symlink():
            try:
                return new_dir.exists() and old_dir.resolve() == new_dir.resolve()
            except OSError:
                return False
        if not old_dir.exists():
            return True
        if not new_dir.is_dir() or new_dir.is_symlink():
            return False

        for source in old_dir.rglob("*"):
            destination = new_dir / source.relative_to(old_dir)
            if source.is_symlink():
                copied = destination.is_symlink() and destination.readlink() == source.readlink()
            elif source.is_dir():
                copied = destination.is_dir() and not destination.is_symlink()
            elif source.is_file():
                copied = destination.is_file() and not destination.is_symlink() and filecmp.cmp(source, destination, shallow=False)
                if not copied and source.parent == old_dir and source.name in ("index.json", "index.jsonl"):
                    preserved = Snapshot._migration_metadata_path(source, new_dir)
                    copied = preserved.is_file() and not preserved.is_symlink() and filecmp.cmp(source, preserved, shallow=False)
            else:
                copied = False
            if not copied:
                return False
        return True

    def _cleanup_old_migration_dir(self, old_dir: Path, new_dir: Path) -> bool:
        """Delete the old directory after its contents are verified at the new path."""
        import logging
        import shutil

        from archivebox.config.permissions import SudoPermission

        if not self._migration_trees_match(old_dir, new_dir):
            logging.getLogger("archivebox.migration").warning(
                f"Refusing to remove unverified migration directory {old_dir}",
            )
            return False

        # Delete old directory
        if old_dir.exists() and not old_dir.is_symlink():
            try:
                # Root-launched commands retain a saved root EUID after dropping
                # privileges, which is needed for legacy trees owned by old UIDs.
                with SudoPermission(uid=0, fallback=True):
                    shutil.rmtree(old_dir)
            except OSError as e:
                logging.getLogger("archivebox.migration").warning(
                    f"Could not remove old migration directory {old_dir}: {e}",
                )
                return False

        # Older migration runs may already have left a timestamp projection.
        if old_dir.is_symlink():
            old_dir.unlink(missing_ok=True)
        return True

    # =========================================================================
    # Path Calculation and Migration Helpers
    # =========================================================================

    @staticmethod
    def extract_domain_from_url(url: str) -> str:
        """
        Extract domain from URL for 0.9.x path structure.
        Uses full hostname with sanitized special chars.

        Examples:
            https://example.com:5797 → example.com_5797
            https://sub.example.com → sub.example.com
            file:///path → localhost
            data:text/html → data
        """
        from urllib.parse import urlparse

        try:
            parsed = urlparse(url)

            if parsed.scheme in ("http", "https"):
                if parsed.port:
                    return f"{parsed.hostname}_{parsed.port}".replace(":", "_")
                return parsed.hostname or "unknown"
            elif parsed.scheme == "file":
                return "localhost"
            elif parsed.scheme:
                return parsed.scheme
            else:
                return "unknown"
        except (TypeError, ValueError):
            return "unknown"

    def get_storage_path_for_version(self, version: str) -> Path:
        """
        Calculate storage path for specific filesystem version.
        Centralizes path logic so it's reusable.

        0.7.x/0.8.x: archive/{timestamp}
        0.9.x: archive/users/{username}/snapshots/YYYYMMDD/{domain}/{uuid}/
        """
        if re.fullmatch(self._FS_TIMESTAMP_VERSION, version) or version in ("0.8.0", "0.8.5"):
            return CONSTANTS.ARCHIVE_DIR / self.timestamp

        elif version in ("0.9.0", "0.9.1", "0.9.2", "0.9.3", "0.9.4", "0.9.5", "1.0.0"):
            username = self.created_by.username

            date_base = self.bookmarked_at or self.created_at
            date_str = date_base.strftime("%Y%m%d") if date_base else "unknown"

            domain = self.extract_domain_from_url(self.url)

            # WHY compact_uuid: rows built from disk imports carry a hyphenated str
            # or uuid.UUID id until reloaded; the on-disk name must not depend on it.
            return CONSTANTS.USERS_DIR / username / CONSTANTS.SNAPSHOTS_DIR_NAME / date_str / domain / compact_uuid(self.id).hex
        else:
            # Unknown version - use current
            return self.get_storage_path_for_version(self._fs_current_version())

    # =========================================================================
    # Loading and Creation from Filesystem (Used by archivebox update ONLY)
    # =========================================================================

    @classmethod
    def load_from_directory(cls, snapshot_dir: Path) -> Optional["Snapshot"]:
        """
        Load existing Snapshot from DB by reading index.jsonl or index.json.

        Reads index file, extracts url+timestamp, queries DB.
        Returns existing Snapshot or None if not found/invalid.
        Does NOT create new snapshots.

        ONLY used by: archivebox update (for orphan detection)
        """
        from archivebox.machine.models import Process

        # Try index.jsonl first (new format), then index.json (legacy)
        jsonl_path = snapshot_dir / CONSTANTS.JSONL_INDEX_FILENAME
        json_path = snapshot_dir / CONSTANTS.JSON_INDEX_FILENAME

        data = None
        if jsonl_path.exists():
            try:
                records = Process.parse_records_from_text(jsonl_path.read_text())
                for record in records:
                    if record.get("type") == "Snapshot":
                        data = record
                        break
            except OSError:
                pass
        if data is None and json_path.exists():
            try:
                with open(json_path) as f:
                    data = json.load(f)
            except (json.JSONDecodeError, OSError):
                pass

        if not data:
            timestamp = cls._select_best_timestamp(
                index_timestamp=None,
                folder_name=snapshot_dir.name,
            )
            if not timestamp:
                return None
            try:
                return cls.objects.select_related("crawl__created_by").get(timestamp=timestamp)
            except cls.DoesNotExist:
                return None
            except cls.MultipleObjectsReturned:
                return cls.objects.select_related("crawl__created_by").filter(timestamp=timestamp).first()

        url = data.get("url")
        if not url:
            timestamp = cls._select_best_timestamp(
                index_timestamp=data.get("timestamp"),
                folder_name=snapshot_dir.name,
            )
            if not timestamp:
                return None
            try:
                return cls.objects.select_related("crawl__created_by").get(timestamp=timestamp)
            except cls.DoesNotExist:
                return None
            except cls.MultipleObjectsReturned:
                return cls.objects.select_related("crawl__created_by").filter(timestamp=timestamp).first()

        # Get timestamp - prefer index file, fallback to folder name
        timestamp = cls._select_best_timestamp(
            index_timestamp=data.get("timestamp"),
            folder_name=snapshot_dir.name,
        )
        folder_timestamp = cls._select_best_timestamp(
            index_timestamp=None,
            folder_name=snapshot_dir.name,
        )

        if not timestamp:
            return None

        # Look up existing (try exact match first, then fuzzy match for truncated timestamps)
        try:
            snapshot = cls.objects.select_related("crawl__created_by").get(url=url, timestamp=timestamp)
            if data.get("id") and uuid.UUID(str(data["id"])) != snapshot.pk:
                raise ValueError("existing snapshot has a different UUID for this URL and timestamp")
            return snapshot
        except cls.DoesNotExist:
            # Try fuzzy match - index.json may have truncated timestamp
            # e.g., index has "1767000340" but DB has "1767000340.624737"
            # Do not fuzzy-match when the legacy folder name itself is a valid
            # timestamp; distinct dirs like 1508259732 and 1508259732.0 must
            # remain distinct snapshots.
            if not folder_timestamp or timestamp != folder_timestamp:
                candidates = cls.objects.select_related("crawl__created_by").filter(url=url, timestamp__startswith=timestamp)
                if candidates.count() == 1:
                    snapshot = candidates.first()
                    if snapshot is None:
                        return None
                    return snapshot
                elif candidates.count() > 1:
                    return candidates.first()
            return None
        except cls.MultipleObjectsReturned:
            # Should not happen with unique constraint
            return cls.objects.select_related("crawl__created_by").filter(url=url, timestamp=timestamp).first()

    @classmethod
    def create_from_directory(cls, snapshot_dir: Path, *, crawl=None, preserve_identity: bool = False, remote=None) -> Optional["Snapshot"]:
        """
        Create new Snapshot from orphaned directory.

        Validates timestamp, ensures uniqueness.
        Returns new UNSAVED Snapshot or None if invalid.

        ONLY used by: archivebox update (for orphan import)
        """
        from archivebox.machine.models import Process

        # Try index.jsonl first (new format), then index.json (legacy)
        jsonl_path = snapshot_dir / CONSTANTS.JSONL_INDEX_FILENAME
        json_path = snapshot_dir / CONSTANTS.JSON_INDEX_FILENAME

        records = []
        data = None
        if jsonl_path.exists():
            try:
                records = Process.parse_records_from_text(jsonl_path.read_text())
                for record in records:
                    if record.get("type") == "Snapshot":
                        data = record
                        break
            except OSError:
                pass
        if data is None and json_path.exists():
            try:
                with open(json_path) as f:
                    data = json.load(f)
            except (json.JSONDecodeError, OSError):
                pass

        if not data or not data.get("url"):
            archive_org_path = snapshot_dir / "archive.org.txt"
            try:
                archived_url = archive_org_path.read_text(encoding="utf-8", errors="replace").strip().splitlines()[0].strip()
            except (IndexError, OSError):
                archived_url = ""

            if archived_url.startswith(("http://", "https://")):
                if "://web.archive.org/web/" in archived_url and "/web/" in archived_url:
                    archive_target = archived_url.split("/web/", 1)[1].split("/", 1)
                    if len(archive_target) == 2:
                        candidate = archive_target[1]
                        if not candidate.startswith(("http://", "https://")) and "/" in candidate:
                            candidate = candidate.split("/", 1)[1]
                        if candidate.startswith(("http://", "https://")):
                            archived_url = candidate

                data = {
                    "url": archived_url,
                    "timestamp": snapshot_dir.name,
                    "title": "",
                }

        if not data:
            return None

        url = data.get("url")
        if not url:
            return None

        # Get and validate timestamp
        timestamp = cls._select_best_timestamp(
            index_timestamp=data.get("timestamp"),
            folder_name=snapshot_dir.name,
        )

        # Modern snapshot timestamps can be numeric identifiers outside the
        # epoch range. Only a dated, identity-preserving import can use one.
        if not timestamp and preserve_identity and data.get("bookmarked_at"):
            raw = str(data.get("timestamp", ""))
            field = cast(models.CharField, cls._meta.get_field("timestamp"))
            if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", raw) and field.max_length and len(raw) <= field.max_length:
                timestamp = raw
        if not timestamp:
            return None

        # A copied capture retains its identity; a collision needs resolution,
        # not a newly issued timestamp that disguises it as another capture.
        if cls.objects.filter(timestamp=timestamp).exists():
            raise ValueError("timestamp belongs to another snapshot")

        # Detect version
        fs_version = cls._detect_fs_version_from_index(data)

        catchall_crawl = crawl
        if catchall_crawl is None:
            system_user_id = get_or_create_system_user_pk()
            catchall_crawl, _ = Crawl.objects.get_or_create(
                label="[migration] orphaned snapshots",
                defaults={
                    "urls": f"# Orphaned snapshot: {url}",
                    "max_depth": 0,
                    "created_by_id": system_user_id,
                    "status": "sealed",
                    "retry_at": None,
                },
            )
        if not preserve_identity and cls.objects.filter(crawl=catchall_crawl, url=url).exists():
            catchall_crawl = Crawl.objects.create(
                label=f"[migration] orphaned snapshot {timestamp}",
                status="sealed",
                retry_at=None,
                urls=url,
                max_depth=0,
                created_by_id=catchall_crawl.created_by_id,
            )

        snapshot_kwargs = {
            "url": url,
            "timestamp": timestamp,
            "title": data.get("title", ""),
            "fs_version": fs_version,
            "crawl": catchall_crawl,
        }
        if data.get("id"):
            # An imported object must compare equal to the same row after a
            # reload, including in sets of live IDs during publication.
            snapshot_kwargs["id"] = compact_uuid(data["id"])
        if preserve_identity:
            snapshot_kwargs.update({key: data[key] for key in ("depth", "config", "notes") if key in data})
        if data.get("downloaded_at"):
            snapshot_kwargs["downloaded_at"] = parse_date(data["downloaded_at"])
        try:
            bookmarked_at = parse_date(data.get("bookmarked_at") or timestamp)
        except (TypeError, ValueError, OSError):
            bookmarked_at = None
        try:
            created_at = parse_date(data.get("created_at"))
        except (TypeError, ValueError, OSError):
            created_at = None
        if bookmarked_at:
            snapshot_kwargs["bookmarked_at"] = bookmarked_at
        if created_at:
            snapshot_kwargs["created_at"] = created_at

        snapshot = cls(**snapshot_kwargs)
        # Directory imports must never enqueue network requests on their own.
        # A failed attempt still counts even when it left no payload files.
        history = data.get("history")
        if (
            snapshot.downloaded_at
            or data.get("archive_results")
            or (isinstance(history, dict) and any(history.values()))
            or any(record.get("type") == "ArchiveResult" for record in records)
            or cls._has_capture_files(snapshot_dir, remote=remote)
        ):
            snapshot.status = cls.StatusChoices.SEALED
            snapshot.retry_at = None
        else:
            snapshot.pause(save=False)
        snapshot._imported_tag_names = Crawl.parse_tag_names(data.get("tags") or "")
        snapshot._imported_dates = {key: parse_date(data[key]) for key in ("created_at", "modified_at") if data.get(key)}
        return snapshot

    @staticmethod
    def _select_best_timestamp(index_timestamp: object | None, folder_name: str) -> str | None:
        """
        Select best timestamp from index.json vs folder name.

        Validates range (1995-2035). When a valid legacy folder name is
        available it is the stable filesystem identity, so preserve it over
        normalized variants like "1508259732.0" found in old index files.
        """

        def is_valid_timestamp(ts: object | None) -> bool:
            if not isinstance(ts, (str, int, float)):
                return False
            try:
                ts_int = int(float(ts))
                # 1995-01-01 to 2035-12-31
                return 788918400 <= ts_int <= 2082758400
            except (TypeError, ValueError, OverflowError):
                return False

        index_valid = is_valid_timestamp(index_timestamp) if index_timestamp else False
        folder_valid = is_valid_timestamp(folder_name)

        if folder_valid:
            return str(folder_name).strip()
        if index_valid and index_timestamp is not None:
            return str(index_timestamp).strip()
        return None

    @classmethod
    def _ensure_unique_timestamp(cls, url: str, timestamp: str) -> str:
        """
        Ensure timestamp is globally unique.
        If there is a collision, add a tiny fractional suffix until unique.
        """
        candidate = str(timestamp)
        base = float(timestamp)
        suffix = 0
        while cls.objects.filter(timestamp=candidate).exists():
            suffix += 1
            candidate = f"{base + (suffix / 1_000_000):.6f}".rstrip("0").rstrip(".")
        return candidate

    @staticmethod
    def _detect_fs_version_from_index(data: dict) -> str:
        """
        Detect fs_version from index.json structure.

        - Has fs_version field: use it
        - Has history dict: 0.7.0
        - Has archive_results list: 0.8.0
        - Default: 0.7.0
        """
        if "fs_version" in data:
            return data["fs_version"]
        if "history" in data and "archive_results" not in data:
            return "0.7.0"
        if "archive_results" in data:
            return "0.8.0"
        return "0.7.0"

    # =========================================================================
    # Index.json Reconciliation
    # =========================================================================

    def reconcile_with_index(self, output_dir: Path | None = None, update_existing_archive_results: bool = True):
        """
        Merge index.json/index.jsonl with DB. DB is source of truth.

        - Title: longest non-URL
        - Tags: preserve DB edits (imported atomically when the row is created)
        - ArchiveResults: keep both (by plugin+start_ts)

        Converts index.json to index.jsonl if needed, then writes back in JSONL format.

        Used by: archivebox update (to sync index with DB)
        """
        import json

        # Try to convert index.json to index.jsonl first
        output_dir = Path(output_dir) if output_dir is not None else Path(self.output_dir)
        self.convert_index_json_to_jsonl(output_dir=output_dir)

        # Check for index.jsonl (preferred) or index.json (legacy)
        jsonl_path = output_dir / CONSTANTS.JSONL_INDEX_FILENAME
        json_path = output_dir / CONSTANTS.JSON_INDEX_FILENAME

        index_data = {}

        if jsonl_path.exists():
            # Read from JSONL format
            jsonl_data = self.read_index_jsonl(output_dir=output_dir)
            if jsonl_data["snapshot"]:
                index_data = jsonl_data["snapshot"]
                # Convert archive_results list to expected format
                index_data["archive_results"] = jsonl_data["archive_results"]
        elif json_path.exists():
            # Fallback to legacy JSON format
            try:
                with open(json_path) as f:
                    index_data = json.load(f)
            except (OSError, TypeError, ValueError, json.JSONDecodeError):
                pass

        # Merge title
        self._merge_title_from_index(index_data)

        # Index files are projections, not subsequent tag-edit commands. In
        # particular, an empty DB tag set may mean the user deliberately cleared
        # it. Only initial directory import is allowed to restore tags from disk.

        # Merge ArchiveResults
        self._merge_archive_results_from_index(index_data, update_existing=update_existing_archive_results)
        if not self._normalize_title_candidate(self.title, snapshot_url=self.url):
            self.title = self.resolved_title or self.title

        # A layout move imports missing results only. Re-serializing an
        # existing manifest from a partial DB makes it conflict with its
        # original in remote storage, even when every output is unchanged.
        if update_existing_archive_results or not jsonl_path.is_file():
            self.write_index_jsonl(output_dir=output_dir)

    def reconcile_with_index_json(self, output_dir: Path | None = None, update_existing_archive_results: bool = True):
        """Deprecated: use reconcile_with_index() instead."""
        return self.reconcile_with_index(output_dir=output_dir, update_existing_archive_results=update_existing_archive_results)

    def _merge_title_from_index(self, index_data: dict):
        """Merge title - prefer longest non-URL title."""
        index_title = self._normalize_title_candidate(index_data.get("title"), snapshot_url=self.url)
        db_title = self._normalize_title_candidate(self.title, snapshot_url=self.url)

        candidates = [t for t in [index_title, db_title] if t]
        if candidates:
            best_title = max(candidates, key=len)
            if self.title != best_title:
                self.title = best_title
        elif self.title:
            self.title = None

    def _merge_archive_results_from_index(self, index_data: dict, update_existing: bool = True):
        """Merge ArchiveResults one row per hook; retries update the existing row."""
        existing = {(ar.plugin, ar.hook_name): ar for ar in ArchiveResult.objects.filter(snapshot=self)}
        if update_existing:
            for archiveresult in existing.values():
                normalized_status = ArchiveResult.normalize_status(archiveresult.status)
                if archiveresult.status != normalized_status:
                    archiveresult.status = normalized_status
                    archiveresult.save(update_fields=["status", "modified_at"])

        # Handle 0.8.x format (archive_results list)
        for result_data in index_data.get("archive_results", []):
            self._create_archive_result_if_missing(result_data, existing, update_existing=update_existing)

        # Handle 0.7.x format (history dict)
        if "history" in index_data and isinstance(index_data["history"], dict):
            for plugin, result_list in index_data["history"].items():
                if isinstance(result_list, list):
                    for result_data in result_list:
                        # Support both old 'extractor' and new 'plugin' keys for backwards compat
                        result_data["plugin"] = result_data.get("plugin") or result_data.get("extractor") or plugin
                        self._create_archive_result_if_missing(result_data, existing, update_existing=update_existing)

    def _create_archive_result_if_missing(
        self,
        result_data: dict,
        existing: dict,
        update_existing: bool = True,
        preserve_identity: bool = False,
    ):
        """Create ArchiveResult if not already in DB."""
        from dateutil import parser
        from django.db import transaction

        from archivebox.machine.models import Machine, Process

        # Support both old 'extractor' and new 'plugin' keys for backwards compat
        plugin = (result_data.get("plugin") or result_data.get("extractor", ""))[:32]
        if not plugin:
            return

        start_ts = None
        if result_data.get("start_ts"):
            try:
                start_ts = parser.parse(result_data["start_ts"])
                if start_ts and timezone.is_naive(start_ts):
                    start_ts = timezone.make_aware(start_ts, timezone.get_current_timezone())
            except (TypeError, ValueError, OverflowError):
                pass

        end_ts = None
        if result_data.get("end_ts"):
            try:
                end_ts = parser.parse(result_data["end_ts"])
                if end_ts and timezone.is_naive(end_ts):
                    end_ts = timezone.make_aware(end_ts, timezone.get_current_timezone())
            except (TypeError, ValueError, OverflowError):
                pass

        # Support both 'output' (legacy) and 'output_str' (new JSONL) field names
        output_str = result_data.get("output_str") or result_data.get("output", "")
        status = ArchiveResult.normalize_status(result_data.get("status") or ArchiveResult.StatusChoices.FAILED)
        process = None
        cmd = result_data.get("cmd") or []
        # Old extractors recorded descriptions such as fetch_page_title(...) as
        # strings. Preserve them verbatim: they are not shell command lines.
        if isinstance(cmd, str):
            cmd = [cmd]
        pwd = result_data.get("pwd") or ""
        output_files = ArchiveResult._normalize_output_files(result_data.get("output_files"))
        output_size = ArchiveResult._coerce_output_file_size(result_data.get("output_size"))
        output_json = result_data.get("output_json")
        output_mimetypes = result_data.get("output_mimetypes", "")

        hook_name = result_data.get("hook_name", "")
        preserve_identity = preserve_identity or bool(result_data.get("id"))
        existing_result = existing.get((plugin, hook_name))
        if existing_result:
            if not update_existing:
                return

            update_fields = []
            if existing_result.status != status:
                existing_result.status = status
                update_fields.append("status")
            if output_str and existing_result.output_str != output_str:
                existing_result.output_str = output_str
                update_fields.append("output_str")
            if output_json and existing_result.output_json != output_json:
                existing_result.output_json = output_json
                update_fields.append("output_json")
            if output_files and existing_result.output_files != output_files:
                existing_result.output_files = output_files
                update_fields.append("output_files")
            if "output_size" in result_data and existing_result.output_size != output_size:
                existing_result.output_size = output_size
                update_fields.append("output_size")
            if output_mimetypes and existing_result.output_mimetypes != output_mimetypes:
                existing_result.output_mimetypes = output_mimetypes
                update_fields.append("output_mimetypes")
            if start_ts and existing_result.start_ts != start_ts:
                existing_result.start_ts = start_ts
                update_fields.append("start_ts")
            if end_ts and existing_result.end_ts != end_ts:
                existing_result.end_ts = end_ts
                update_fields.append("end_ts")
            if update_fields:
                existing_result.save(update_fields=[*update_fields, "modified_at"])
            return

        # Machine.current() can probe the host and sanitize config. Do that before
        # atomic() so the transaction below only covers the two related row writes.
        machine = Machine.current() if (cmd or pwd) and not preserve_identity else None
        with transaction.atomic():
            if machine is not None:
                process = Process.objects.create(
                    machine=machine,
                    process_type=Process.TypeChoices.HOOK,
                    worker_type="archiveresult",
                    cmd=cmd,
                    pwd=pwd,
                    status=Process.StatusChoices.EXITED,
                    exit_code=0 if status in ("succeeded", "skipped", "noresults") else 1,
                    started_at=start_ts,
                    ended_at=end_ts,
                )

            archiveresult = ArchiveResult.objects.create(
                **({"id": compact_uuid(result_data["id"])} if preserve_identity else {}),
                snapshot=self,
                plugin=plugin,
                hook_name=hook_name,
                status=status,
                output_str=output_str,
                output_json=output_json,
                output_files=output_files,
                output_size=output_size,
                output_mimetypes=output_mimetypes,
                start_ts=start_ts,
                end_ts=end_ts,
                process=process,
            )
        # Filesystem hydration must stay outside the insert transaction. Restore
        # historical dates afterward so deriving missing sizes cannot redate it.
        dates = {key: parse_date(result_data[key]) for key in ("created_at", "modified_at") if result_data.get(key)}
        if dates:
            if not archiveresult.output_files:
                archiveresult.update_output_metadata_from_filesystem()
            ArchiveResult.objects.filter(pk=archiveresult.pk).update(**dates)
            for key, value in dates.items():
                setattr(archiveresult, key, value)
        existing[(plugin, hook_name)] = archiveresult

    def write_index_json(self):
        """Write index.json in 0.9.x format (deprecated, use write_index_jsonl)."""
        import json

        index_path = Path(self.output_dir) / "index.json"

        data = {
            "url": self.url,
            "timestamp": self.timestamp,
            "title": self.title or "",
            "tags": ",".join(sorted(self.tags.values_list("name", flat=True))),
            "fs_version": self.fs_version,
            "bookmarked_at": self.bookmarked_at.isoformat() if self.bookmarked_at else None,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "archive_results": [
                {
                    "plugin": ar.plugin,
                    "status": ar.status,
                    "start_ts": ar.start_ts.isoformat() if ar.start_ts else None,
                    "end_ts": ar.end_ts.isoformat() if ar.end_ts else None,
                    "output": ar.output_str or "",
                    "cmd": ar.cmd if isinstance(ar.cmd, list) else [],
                    "pwd": ar.pwd,
                }
                for ar in ArchiveResult.objects.filter(snapshot=self).order_by("start_ts")
            ],
        }

        index_path.parent.mkdir(parents=True, exist_ok=True)
        with open(index_path, "w") as f:
            json.dump(data, f, indent=2, sort_keys=True)

    def write_index_jsonl(self, output_dir: Path | None = None, *, snapshot_record: dict | None = None, deleted_result_id=None):
        """
        Write index.jsonl in flat JSONL format.

        Each line is a JSON record with a 'type' field:
        - Snapshot: snapshot metadata (crawl_id, url, tags, etc.)
        - ArchiveResult: extractor results (plugin, status, output, etc.)
        - Binary: binary info used for the extraction
        - Process: process execution details (cmd, exit_code, timing, etc.)
        """
        import json

        output_dir = Path(output_dir) if output_dir is not None else Path(self.output_dir)
        index_path = output_dir / CONSTANTS.JSONL_INDEX_FILENAME
        index_path.parent.mkdir(parents=True, exist_ok=True)

        # Sealing reads every hook, but the JSONL records only include execution metadata.
        archive_results = list(
            self.archiveresult_set.select_related("process__binary")
            .defer("process__env", "process__stdout", "process__stderr")
            .order_by("start_ts"),
        )

        # Build canonical records before replacing the file so legacy records
        # without a corresponding DB row can be retained byte-for-byte.
        binaries_seen = set()
        processes_seen = set()
        # Sealing publishes its intended terminal record before committing that
        # status to the DB. The DB lease remains authoritative until that commit.
        records = [snapshot_record if snapshot_record is not None else self.to_json(), self.crawl.to_json()]
        for ar in archive_results:
            process = ar.process_record
            if process and process.binary and process.binary_id not in binaries_seen:
                binaries_seen.add(process.binary_id)
                records.append(process.binary.to_json())
            if process and process.id not in processes_seen:
                processes_seen.add(process.id)
                records.append(process.to_json())
            records.append(ar.to_json(snapshot_output_dir=output_dir))

        canonical_keys = {
            (record.get("type"), str(record.get("id"))) for record in records if record.get("type") and record.get("id") is not None
        }
        preserved_lines = []
        if index_path.exists():
            # Iterate physical JSONL lines: splitlines() also splits valid
            # Unicode string contents and would corrupt retained evidence.
            with index_path.open(encoding="utf-8") as source:
                for line in source:
                    try:
                        existing_record = json.loads(line)
                    except json.JSONDecodeError:
                        preserved_lines.append(line)
                        continue
                    if existing_record.get("type") == "Snapshot":
                        records[0] = {**existing_record, **records[0]}
                        continue
                    key = (existing_record.get("type"), str(existing_record.get("id")))
                    # Keep unknown historical rows, but never re-import a
                    # result explicitly removed from this snapshot.
                    if deleted_result_id and key == ("ArchiveResult", deleted_result_id):
                        continue
                    if existing_record.get("id") is None or key not in canonical_keys:
                        preserved_lines.append(line)

        tmp_index_path = index_path.with_name(f".{index_path.name}.tmp")
        with open(tmp_index_path, "w", encoding="utf-8") as f:
            f.write(json.dumps(records[0]) + "\n")
            for line in preserved_lines:
                f.write(line)
                if not line.endswith("\n"):
                    f.write("\n")
            for record in records[1:]:
                f.write(json.dumps(record) + "\n")
        os.replace(tmp_index_path, index_path)

    def read_index_jsonl(self, output_dir: Path | None = None) -> dict:
        """
        Read index.jsonl and return parsed records grouped by type.

        Returns dict with keys: 'snapshot', 'archive_results', 'binaries', 'processes'
        """
        from archivebox.machine.models import Process
        from archivebox.misc.jsonl import (
            TYPE_ARCHIVERESULT,
            TYPE_BINARY,
            TYPE_BINARYREQUEST,
            TYPE_PROCESS,
            TYPE_SNAPSHOT,
        )

        output_dir = Path(output_dir) if output_dir is not None else Path(self.output_dir)
        index_path = output_dir / CONSTANTS.JSONL_INDEX_FILENAME
        result: dict[str, Any] = {
            "snapshot": None,
            "archive_results": [],
            "binaries": [],
            "processes": [],
        }

        if not index_path.exists():
            return result

        records = Process.parse_records_from_text(index_path.read_text())
        for record in records:
            record_type = record.get("type")
            if record_type == TYPE_SNAPSHOT:
                result["snapshot"] = record
            elif record_type == TYPE_ARCHIVERESULT:
                result["archive_results"].append(record)
            elif record_type in {TYPE_BINARYREQUEST, TYPE_BINARY}:
                result["binaries"].append(record)
            elif record_type == TYPE_PROCESS:
                result["processes"].append(record)

        return result

    def convert_index_json_to_jsonl(self, output_dir: Path | None = None) -> bool:
        """
        Convert index.json to index.jsonl format.

        Reads existing index.json and creates index.jsonl while preserving the
        original JSON byte-for-byte for unknown legacy metadata.
        Returns True if conversion was performed, False if no conversion needed.
        """
        import json

        output_dir = Path(output_dir) if output_dir is not None else Path(self.output_dir)
        json_path = output_dir / CONSTANTS.JSON_INDEX_FILENAME
        jsonl_path = output_dir / CONSTANTS.JSONL_INDEX_FILENAME

        # Skip if already converted or no json file exists. Keep a divergent
        # legacy JSON index intact instead of silently discarding its metadata.
        if jsonl_path.exists():
            return False
        if not json_path.exists():
            return False

        try:
            with open(json_path) as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError):
            return False

        # Detect format version and extract records
        fs_version = data.get("fs_version", "0.7.0")

        records = []
        snapshot_record = {
            "type": "Snapshot",
            "id": str(self.id),
            "crawl_id": str(self.crawl_id) if self.crawl_id else None,
            "url": data.get("url", self.url),
            "timestamp": data.get("timestamp", self.timestamp),
            "title": data.get("title", self.title or ""),
            "tags": data.get("tags", ""),
            "fs_version": fs_version,
            "bookmarked_at": data.get("bookmarked_at"),
            "created_at": data.get("created_at"),
        }
        records.append(snapshot_record)

        # Handle 0.8.x/0.9.x format (archive_results list)
        for result_data in data.get("archive_results", []):
            ar_record = {
                **{key: result_data[key] for key in ("id", "created_at", "modified_at") if result_data.get(key)},
                "type": "ArchiveResult",
                "snapshot_id": str(self.id),
                "plugin": result_data.get("plugin", ""),
                "hook_name": result_data.get("hook_name", ""),
                "status": result_data.get("status") or ArchiveResult.StatusChoices.FAILED,
                "output_str": result_data.get("output_str") or result_data.get("output", ""),
                "output_json": result_data.get("output_json"),
                "output_files": result_data.get("output_files"),
                "output_size": result_data.get("output_size"),
                "output_mimetypes": result_data.get("output_mimetypes", ""),
                "start_ts": result_data.get("start_ts"),
                "end_ts": result_data.get("end_ts"),
            }
            if result_data.get("cmd"):
                ar_record["cmd"] = result_data["cmd"]
            if result_data.get("pwd"):
                ar_record["pwd"] = result_data["pwd"]
            records.append(ar_record)

        # Handle 0.7.x format (history dict)
        if "history" in data and isinstance(data["history"], dict):
            for plugin, result_list in data["history"].items():
                if not isinstance(result_list, list):
                    continue
                for result_data in result_list:
                    ar_record = {
                        **{key: result_data[key] for key in ("id", "created_at", "modified_at") if result_data.get(key)},
                        "type": "ArchiveResult",
                        "snapshot_id": str(self.id),
                        "plugin": result_data.get("plugin") or result_data.get("extractor") or plugin,
                        "hook_name": result_data.get("hook_name", ""),
                        "status": result_data.get("status") or ArchiveResult.StatusChoices.FAILED,
                        "output_str": result_data.get("output_str") or result_data.get("output", ""),
                        "output_json": result_data.get("output_json"),
                        "output_files": result_data.get("output_files"),
                        "output_size": result_data.get("output_size"),
                        "output_mimetypes": result_data.get("output_mimetypes", ""),
                        "start_ts": result_data.get("start_ts"),
                        "end_ts": result_data.get("end_ts"),
                    }
                    if result_data.get("cmd"):
                        ar_record["cmd"] = result_data["cmd"]
                    if result_data.get("pwd"):
                        ar_record["pwd"] = result_data["pwd"]
                    records.append(ar_record)

        jsonl_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_jsonl_path = jsonl_path.with_name(f".{jsonl_path.name}.tmp")
        with open(tmp_jsonl_path, "w", encoding="utf-8") as f:
            f.write("".join(json.dumps(record) + "\n" for record in records))
        os.replace(tmp_jsonl_path, jsonl_path)

        return True

    # =========================================================================
    # Snapshot Utilities
    # =========================================================================

    @staticmethod
    def move_directory_to_invalid(snapshot_dir: Path):
        """
        Move invalid directory to data/invalid/YYYYMMDD/.

        Used by: archivebox update (when encountering invalid directories)
        """
        import shutil

        invalid_dir = CONSTANTS.DATA_DIR / "invalid" / datetime.now(UTC).strftime("%Y%m%d")
        invalid_dir.mkdir(parents=True, exist_ok=True)

        dest = invalid_dir / snapshot_dir.name
        counter = 1
        while dest.exists():
            dest = invalid_dir / f"{snapshot_dir.name}_{counter}"
            counter += 1

        try:
            shutil.move(str(snapshot_dir), str(dest))
        except OSError:
            return

    @classmethod
    def find_and_merge_duplicates(cls) -> int:
        """
        Find and merge snapshots with same url:timestamp.
        Returns count of duplicate sets merged.

        Used by: archivebox update (Phase 3: deduplication)
        """
        from django.db.models import Count

        duplicates = cls.objects.values("url", "timestamp").annotate(count=Count("id")).filter(count__gt=1)

        merged = 0
        for dup in duplicates.iterator(chunk_size=500):
            snapshots = list(
                cls.objects.filter(url=dup["url"], timestamp=dup["timestamp"]).order_by("created_at"),  # Keep oldest
            )

            if len(snapshots) > 1:
                try:
                    cls._merge_snapshots(snapshots)
                    merged += 1
                except OSError:
                    continue

        return merged

    @classmethod
    def _merge_snapshots(cls, snapshots: Sequence["Snapshot"]):
        """
        Merge exact duplicates.
        Keep oldest, union files + ArchiveResults.
        """
        import shutil

        keeper = snapshots[0]
        duplicates = snapshots[1:]

        keeper_dir = Path(keeper.output_dir)

        for dup in duplicates:
            dup_dir = Path(dup.output_dir)

            # Merge files
            if dup_dir.exists() and dup_dir != keeper_dir:
                for dup_file in dup_dir.rglob("*"):
                    if not dup_file.is_file():
                        continue

                    rel = dup_file.relative_to(dup_dir)
                    keeper_file = keeper_dir / rel

                    if not keeper_file.exists():
                        keeper_file.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(dup_file, keeper_file)

                try:
                    shutil.rmtree(dup_dir)
                except OSError:
                    continue

            # Merge tags
            for tag in dup.tags.all():
                keeper.add_tag_ids([tag.pk])

            # Move each hook result, merging only an exact identity collision.
            for result in ArchiveResult.objects.filter(snapshot=dup):
                existing = ArchiveResult.objects.filter(
                    snapshot=keeper,
                    plugin=result.plugin,
                    hook_name=result.hook_name,
                ).first()
                if existing is None:
                    result.snapshot = keeper
                    result.save(update_fields=["snapshot", "modified_at"])
                    continue

                output_files = {**(existing.output_files or {}), **(result.output_files or {})}
                existing.output_files = output_files
                existing.output_size = max(
                    sum(
                        ArchiveResult._coerce_output_file_size(metadata.get("size"))
                        for metadata in output_files.values()
                        if isinstance(metadata, dict)
                    ),
                    existing.output_size,
                    result.output_size,
                )
                if result.modified_at >= existing.modified_at:
                    existing.status = result.status
                    existing.output_str = result.output_str
                    existing.output_json = result.output_json
                    existing.start_ts = result.start_ts
                    existing.end_ts = result.end_ts
                existing.output_mimetypes = ",".join(
                    sorted(
                        {
                            mimetype.strip()
                            for value in (existing.output_mimetypes, result.output_mimetypes)
                            for mimetype in value.split(",")
                            if mimetype.strip()
                        },
                    ),
                )
                existing.save()
                result.delete()

            # Delete
            dup.delete()

    # =========================================================================
    # Output Directory Properties
    # =========================================================================

    @property
    def output_dir_parent(self) -> str:
        return "archive"

    @property
    def output_dir_name(self) -> str:
        return str(self.timestamp)

    def archive(self, overwrite=False, methods=None):
        updates = {
            "status": self.StatusChoices.QUEUED,
            "retry_at": timezone.now(),
        }
        if overwrite:
            updates["downloaded_at"] = None
            # A pending extract --plugins must not narrow a full overwrite.
            if "RETRY_PLUGINS" in self.config:
                updates["config"] = {key: value for key, value in self.config.items() if key != "RETRY_PLUGINS"}
        updated = self.update_and_requeue(**updates)
        if updated and overwrite:
            self.clear_retry_tags()
        return int(updated)

    @admin.display(description="Tags")
    def tags_str(self) -> str | None:
        if "_tags_str_cached" in self.__dict__:
            return self._tags_str_cached
        return ",".join(sorted(tag.name for tag in self.tags.all()))

    def plugin_output_path(self, plugin: str, archive_results=None) -> str | None:
        """Return the first declared successful output path for one plugin."""
        from archivebox.plugins.discovery import get_archive_result_names, get_screenshot_filenames

        result_names = get_archive_result_names(plugin)
        if archive_results is None:
            for cache_name in ("_snapshot_card_results", "_admin_output_results", "_admin_archiveresults"):
                if cache_name in self.__dict__:
                    archive_results = self.__dict__[cache_name]
                    break
        if archive_results is None:
            archive_results = self.__dict__.get("_prefetched_objects_cache", {}).get("archiveresult_set")
        if archive_results is None:
            archive_results = self.archiveresult_set.filter(plugin__in=result_names, status=ArchiveResult.StatusChoices.SUCCEEDED).only(
                "plugin",
                "status",
                "output_str",
                "output_files",
            )

        if get_screenshot_filenames(plugin):
            # An extension upload and a server capture can coexist. Prefer the
            # requested provider before using its aliases, regardless of DB order.
            providers = (plugin, *result_names)
            archive_results = sorted(
                (result for result in archive_results if result.plugin in result_names),
                key=lambda result: providers.index(result.plugin),
            )
        for result in archive_results:
            if result.plugin not in result_names or result.status != ArchiveResult.StatusChoices.SUCCEEDED:
                continue
            try:
                output_path = result.embed_path()
            except (TypeError, ValueError, OverflowError):
                continue
            if output_path:
                return output_path
        return None

    @staticmethod
    def progress_bar(stats):
        from django.utils.html import format_html

        # Count every finished hook, including those that produced no output.
        completed = stats["succeeded"] + stats["failed"] + stats["skipped"] + stats["noresults"]
        total = stats["total"]
        # HTML requires a positive max even before the first hook is scheduled.
        return format_html(
            '<progress value="{}" max="{}" title="{}/{}" style="display: block; width: 90px; height: 12px; accent-color: #3b82f6;"></progress>',
            completed,
            total or 1,
            completed,
            total,
        )

    def icons(self, path: str | None = None, prefix: str = "/", quote_paths: bool = False) -> str:
        """Generate HTML icons showing which extractor plugins have succeeded for this snapshot"""
        from django.utils.html import format_html

        from archivebox.core.routes_util import build_snapshot_detail_path, build_snapshot_index_path, get_snapshot_output_anchor

        def calc_icons():
            from archivebox.plugins.output_groups import (
                OUTPUT_GROUPS,
                display_plugin_name,
                output_group_for_plugin,
                order_output_plugins,
                plugin_icon_is_hidden,
                plugin_output_sizes,
            )

            results = list(self.archiveresult_set.all())
            archive_results = {r.plugin: r for r in results if r.status == "succeeded" and (r.output_files or r.output_str)}
            ordered_plugins = order_output_plugins(archive_results, plugin_output_sizes(results))
            archive_path = path or self.archive_path_from_db
            icons_by_group: dict[str, list[dict[str, object]]] = {group_id: [] for group_id, _ in OUTPUT_GROUPS}

            for plugin in ordered_plugins:
                if plugin_icon_is_hidden(plugin):
                    continue
                result = archive_results[plugin]
                icon = mark_safe(get_plugin_icon(plugin))

                # Skip plugins with empty icons that have no output
                # (e.g., staticfile only shows when there's actual output)
                if not icon.strip():
                    continue

                embed_path = result.embed_path()
                if not embed_path or str(embed_path).strip() in (".", "/", "./"):
                    continue
                output_path = Path(str(embed_path))
                if quote_paths and (
                    output_path.is_absolute() or ".." in output_path.parts or not (Path(self.output_dir) / output_path).exists()
                ):
                    continue
                group_id = output_group_for_plugin(plugin)
                anchor_path = get_snapshot_output_anchor(plugin, embed_path)
                icons_by_group[group_id].append(
                    {
                        "plugin": plugin,
                        "icon": icon,
                        "href": (
                            build_snapshot_index_path(archive_path, output_path=anchor_path, prefix=prefix)
                            if quote_paths
                            else build_snapshot_detail_path(archive_path, output_path=anchor_path, prefix=prefix)
                        ),
                        "existing": True,
                    },
                )

            output = []
            for group_id, label in OUTPUT_GROUPS:
                icons = icons_by_group[group_id]
                if icons:
                    top = icons[0]
                    front_index = 0
                    pile_column = len(output)
                    top_html = format_html(
                        '<a href="{}" class="exists-{} files-icon-pile-top files-icon-pile-cover files-icon-plugin--{}" aria-label="{}" data-tooltip="{}" style="--files-icon-front-index:{}">{}</a>',
                        top["href"],
                        str(top["existing"]),
                        top["plugin"],
                        label,
                        label,
                        front_index,
                        top["icon"],
                    )
                    members = []
                    for index, item in enumerate(icons):
                        row = index // 5
                        member_top = 26 + row * 18
                        row_offset = (5 - min(5, len(icons) - row * 5)) * 11 + 3
                        member_left = 3 + row_offset + (index % 5) * 22 - pile_column * 22
                        members.append(
                            format_html(
                                '<a href="{}" class="exists-{} files-icon-plugin--{}" aria-label="{}" data-tooltip="{}" style="--files-icon-index:{};--files-icon-row:{};--files-icon-column:{};--files-icon-row-offset:{}px;--files-icon-member-left:{}px;--files-icon-member-top:{}px">{}</a>',
                                item["href"],
                                str(item["existing"]),
                                item["plugin"],
                                display_plugin_name(str(item["plugin"])),
                                item["plugin"],
                                index,
                                row,
                                index % 5,
                                row_offset,
                                member_left,
                                member_top,
                                item["icon"],
                            ),
                        )
                    pile_contents = format_html(
                        '<span class="files-icon-pile-backplate" aria-hidden="true"></span><span class="files-icon-pile-hover-bridge" aria-hidden="true"></span>{}{}',
                        top_html,
                        mark_safe("".join(str(icon) for icon in members)),
                    )
                    output.append(
                        format_html(
                            '<span class="files-icon-pile files-icon-pile--{}" role="group" aria-label="{} saved outputs" style="--files-icon-count:{};--files-icon-pile-column:{};--files-icon-front-index:{};--files-icon-popup-left:{}px;--files-icon-front-offset:{}px;--files-icon-bridge-start:{}px;--files-icon-bridge-end:{}px;--files-icon-rows:{};--files-icon-card-height:{}px;--files-icon-card-width:{}px">{}</span>',
                            group_id,
                            label,
                            len(icons),
                            pile_column,
                            front_index,
                            pile_column * -22,
                            front_index * 2,
                            pile_column * 22 + front_index * 2,
                            pile_column * 22 + front_index * 2 + 16,
                            (len(icons) + 4) // 5,
                            ((len(icons) + 4) // 5) * 18 + 8,
                            116,
                            pile_contents,
                        ),
                    )

            return format_html(
                '<span class="files-icons" style="font-size: 1em;">{}</span>',
                mark_safe("".join(str(pile) for pile in output)),
            )

        return calc_icons()

    @property
    def api_url(self) -> str:
        return str(reverse_lazy("api-1:get_snapshot", args=[self.id]))

    def get_absolute_url(self):
        from archivebox.core.routes_util import build_snapshot_detail_path

        return build_snapshot_detail_path(self.archive_path_from_db)

    @cached_property
    def domain(self) -> str:
        return url_domain(self.url)

    @property
    def title_stripped(self) -> str:
        return (self.title or "").strip()

    @staticmethod
    def _normalize_title_candidate(candidate: str | None, *, snapshot_url: str) -> str:
        decoded_candidate = htmldecode(candidate)
        title = htmldecode(sanitize_html_text(decoded_candidate))
        title = " ".join(line.strip() for line in title.splitlines() if line.strip()).strip()
        if not title:
            return ""
        if title.lower() in {"pending...", "no title found", "unable to detect page title"}:
            return ""
        if title == snapshot_url:
            return ""
        if title.startswith(("http://", "https://")):
            return ""
        if "/" in title and title.lower().endswith(".txt"):
            return ""
        return title

    @property
    def resolved_title(self) -> str:
        from archivebox.plugins.discovery import get_snapshot_role_names, read_plugin_output_text

        stored_title = self._normalize_title_candidate(self.title, snapshot_url=self.url)
        if stored_title:
            return stored_title
        names = get_snapshot_role_names("title_source")
        loaded_results = self.__dict__.get("_admin_archiveresults")
        if loaded_results is None:
            loaded_results = list(
                self.archiveresult_set.filter(plugin__in=names, status=ArchiveResult.StatusChoices.SUCCEEDED)
                .exclude(output_str="")
                .order_by("-start_ts", "-end_ts", "-created_at")
                .only("plugin", "output_str", "status"),
            )
        else:
            loaded_results = list(reversed(loaded_results))
        for name in names:
            for result in loaded_results:
                if result.plugin != name or result.status != ArchiveResult.StatusChoices.SUCCEEDED:
                    continue
                value = read_plugin_output_text(name, self.output_dir, result.output_str)
                if title := self._normalize_title_candidate(value, snapshot_url=self.url):
                    return title
        for name in names:
            value = read_plugin_output_text(name, self.output_dir)
            if title := self._normalize_title_candidate(value, snapshot_url=self.url):
                return title
        return ""

    @cached_property
    def hashes_index(self) -> dict[str, dict[str, Any]]:
        from archivebox.plugins.discovery import get_snapshot_file_inventory

        try:
            return get_snapshot_file_inventory(self.output_dir) or {}
        except (OSError, TypeError, ValueError):
            return {}

    def cache_candidates(self, *, shared: bool = False, config: dict | None = None) -> list[dict[str, str | bool]]:
        """Return scoped snapshot paths for hooks using a time-bounded database lookup."""
        from contextlib import ExitStack
        from time import monotonic
        from django.db import connections

        from archivebox.config.common import parse_delete_after
        from archivebox.misc.archive_ownership import same_archive_owner

        result = []
        deadline = monotonic() + 0.1
        try:
            parsed = urlsplit(self.url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname or len(self.url) > 8192:
                return []
            schedule_id = (
                self.crawl.schedule_id if self.depth == 0 and not parse_delete_after(self.get_delete_after_config_value()) else None
            )
            alias = self._state.db or "default"
            db = connections[alias]
            scoped = (
                Snapshot.objects.using(alias)
                .filter(
                    status="sealed",
                    crawl__created_by_id=self.crawl.created_by_id,
                    crawl__persona_id=self.crawl.persona_id,
                    permissions=self.permissions,
                )
                .exclude(pk=self.pk)
                .select_related("crawl__created_by")
                .only(
                    "url",
                    "timestamp",
                    "bookmarked_at",
                    "created_at",
                    "fs_version",
                    "crawl__created_by__username",
                    "depth",
                    "delete_at",
                    "crawl__schedule_id",
                    "retry_at",
                    "crawl__delete_at",
                )
                .order_by("-created_at", "-pk")
            )
            seen = set()
            size = 0
            current_path = self.get_storage_path_for_version(self.fs_version) if shared else None
            with ExitStack() as stack, db.cursor() as cursor:
                if db.vendor == "sqlite":
                    raw = db.connection
                    busy = cursor.execute("PRAGMA busy_timeout").fetchone()[0]
                    cursor.execute("PRAGMA busy_timeout=0")
                    stack.callback(raw.execute, f"PRAGMA busy_timeout={int(busy)}")
                    stack.enter_context(transaction.atomic(using=alias))
                    raw.set_progress_handler(lambda: int(monotonic() >= deadline), 500)
                    stack.callback(raw.set_progress_handler, None, 0)
                elif db.vendor == "postgresql":
                    stack.enter_context(transaction.atomic(using=alias))
                else:
                    return []

                def collect(rows, limit):
                    nonlocal size
                    remaining = int((deadline - monotonic()) * 1000)
                    if remaining < 1:
                        raise TimeoutError
                    if db.vendor == "postgresql":
                        cursor.execute(f"SET LOCAL statement_timeout = '{remaining}ms'")
                    for row in rows[:limit]:
                        if row.pk in seen or len(row.url) > 8192:
                            continue
                        path = row.get_storage_path_for_version(row.fs_version).relative_to(CONSTANTS.DATA_DIR)
                        if ".." in path.parts:
                            continue
                        hint: dict[str, str | bool] = {"url": row.url, "snapdir": str(path), "created_at": row.created_at.isoformat()}
                        # A link outlives the cache entry. Never point it at a
                        # snapshot due for retry or automatic deletion.
                        if (
                            current_path is not None
                            and not row.delete_at
                            and not row.crawl.delete_at
                            and not row.retry_at
                            and same_archive_owner(
                                CONSTANTS.USERS_DIR,
                                current_path,
                                CONSTANTS.DATA_DIR / path,
                            )
                        ):
                            hint["shared"] = True
                        if (
                            schedule_id
                            and row.crawl.schedule_id == schedule_id
                            and row.depth == 0
                            and row.url == self.url
                            and not row.delete_at
                            and not row.crawl.delete_at
                        ):
                            hint["same_schedule"] = True
                        size += len(json.dumps(hint))
                        if size > 32000:
                            raise OverflowError
                        seen.add(row.pk)
                        result.append(hint)

                collect(scoped.filter(url=self.url), 20)
                if len(result) == 20 and config:
                    # Repeated visits can push the original file out of the
                    # recent window. Cache paths only nominate IDs. Regenerate
                    # every path after a fresh DB check of the live access scope.
                    from abx_plugins.plugins.base.download_cache import cached_snapshot_dirs
                    from archivebox.plugins.discovery import plugin_modules

                    # Only the downloader knows which URL and options identify
                    # its output. Host policy here is limited to access checks.
                    ids = set()
                    for name in cached_snapshot_dirs(config, self.url, plugin_modules("download_cache")):
                        if isinstance(name, str) and re.fullmatch(r"[0-9a-f]{32}", Path(name).name):
                            ids.add(uuid.UUID(hex=Path(name).name))
                    if ids:
                        collect(scoped.filter(pk__in=ids, url=self.url), len(ids))
                root = f"{parsed.scheme}://{parsed.netloc}"
                path = parsed.path.rstrip("/")
                if not (parsed.query or parsed.fragment):
                    path = path.rpartition("/")[0]
                parents = []
                while len(parents) < 16:
                    parents.append(root + path)
                    if not path:
                        break
                    path = path.rpartition("/")[0]
                for parent in parents:
                    collect(scoped.filter(url__in=(parent, parent + "/")).exclude(url=self.url), 1)
                for parent in parents:
                    prefix = parent + "/"
                    descendants = scoped.filter(url__startswith=prefix).exclude(url__in=(self.url, prefix))
                    if db.vendor == "sqlite":
                        # Binary range uses the normal URL index even with case-insensitive LIKE.
                        descendants = descendants.filter(url__gte=prefix, url__lt=parent + "0")
                    collect(descendants, 1)
        except Exception:
            # A timeout, unavailable database or unusable historical row only drops hints.
            pass
        return result

    def storage_path_candidates(self) -> tuple[Path, ...]:
        """Return the existing layout choices in precedence order, without touching storage."""
        current = self.get_storage_path_for_version(self.fs_version)
        if self.fs_version == self._fs_current_version():
            return (current,)
        paths = [current]
        if self.fs_version in ("0.9.0", "0.9.1", "0.9.2", "0.9.3", "0.9.4", "0.9.5", "1.0.0"):
            paths.append(current.with_name(str(uuid.UUID(str(self.id)))))
        paths.append(CONSTANTS.ARCHIVE_DIR / self.timestamp)
        return tuple(paths)

    @property
    def output_dir(self) -> Path:
        """The filesystem path to the snapshot's output directory."""
        from archivebox.misc.replay_open import select_output_root

        return select_output_root(self.storage_path_candidates())

    def ensure_crawl_symlink(self, *, crawl_dir: Path | None = None, snapshot_dir: Path | None = None) -> None:
        """Ensure snapshot is symlinked under its crawl output directory."""
        import os
        from pathlib import Path

        from archivebox.misc.archive_ownership import archive_path_owner

        if crawl_dir is None:
            if not self.crawl_id:
                return
            try:
                crawl = self.crawl
            except ObjectDoesNotExist:
                crawl = None
            if crawl is None:
                crawl = Crawl.objects.filter(id=self.crawl_id).select_related("created_by").first()
            if not crawl:
                return
            # Keep a historical crawl tree in place behind its canonical alias
            # before creating this snapshot's projection; never merge whole trees.
            crawl.migrate_legacy_output_dir()
            crawl_dir = Path(crawl.output_dir)

        domain = self.extract_domain_from_url(self.url)

        link_path = Path(crawl_dir) / CONSTANTS.SNAPSHOTS_DIR_NAME / domain / compact_uuid(self.id).hex
        link_parent = link_path.parent
        target = Path(snapshot_dir) if snapshot_dir is not None else Path(self.output_dir)
        username = self.created_by.username
        users = CONSTANTS.USERS_DIR

        try:
            resolved_users = users.resolve()
            resolved_parent = link_parent.resolve()
            resolved_target = target.resolve()
            if archive_path_owner(users, link_parent) != username or archive_path_owner(resolved_users, resolved_parent) != username:
                return
            # Historical timestamp directories never carried a username. Keep the
            # DB's exact historical location, not a link pretending to be that tree.
            legacy = CONSTANTS.ARCHIVE_DIR / self.timestamp
            if target == legacy and legacy in self.storage_path_candidates():
                if resolved_target != CONSTANTS.ARCHIVE_DIR.resolve() / self.timestamp:
                    return
            elif archive_path_owner(users, target) != username or archive_path_owner(resolved_users, resolved_target) != username:
                return

            link_parent.mkdir(parents=True, exist_ok=True)
            if link_path.is_symlink():
                if link_path.resolve() == resolved_target:
                    return
                link_path.unlink(missing_ok=True)
            elif link_path.exists():
                return
            link_path.symlink_to(os.path.relpath(resolved_target, resolved_parent), target_is_directory=True)
        except (OSError, RuntimeError, ValueError):
            return

    def remove_legacy_archive_symlink(self) -> None:
        """Remove a stale archive/<timestamp> compatibility projection."""
        legacy_path = CONSTANTS.ARCHIVE_DIR / self.timestamp
        current_path = self.get_storage_path_for_version(self._fs_current_version())
        if not legacy_path.is_symlink() or not current_path.exists():
            return

        try:
            points_to_current_path = legacy_path.resolve(strict=True) == current_path.resolve(strict=True)
        except OSError:
            points_to_current_path = False

        if points_to_current_path:
            legacy_path.unlink(missing_ok=True)

    def reconcile_filesystem_links(self) -> None:
        """Repair filesystem projections after a save or migration."""
        self.remove_legacy_archive_symlink()
        self.ensure_crawl_symlink()

    @cached_property
    def legacy_archive_path(self) -> str:
        return f"{CONSTANTS.ARCHIVE_DIR_NAME}/{self.timestamp}"

    @classmethod
    def archive_path_for_values(
        cls,
        *,
        fs_version: str,
        timestamp: str,
        snapshot_id,
        url: str,
        username: str = "web",
        bookmarked_at=None,
        created_at=None,
    ) -> str:
        """Build the public detail path without consulting the filesystem."""
        legacy_path = f"{CONSTANTS.ARCHIVE_DIR_NAME}/{timestamp}"
        if fs_version not in ("0.9.0", "0.9.1", "0.9.2", "0.9.3", "0.9.4", "0.9.5", "1.0.0"):
            return legacy_path

        date_base = bookmarked_at or created_at
        if not date_base:
            return legacy_path

        username = username if username and username != "system" else "web"
        date_str = date_base.strftime("%Y%m%d")
        domain = cls.extract_domain_from_url(url)
        return f"{username}/{date_str}/{domain}/{snapshot_id}"

    @cached_property
    def archive_path_from_db(self) -> str:
        """Best-effort public URL path derived from DB fields only."""
        username = "web"
        if self.fs_version in ("0.9.0", "0.9.1", "0.9.2", "0.9.3", "0.9.4", "0.9.5", "1.0.0"):
            crawl = self.crawl if self.crawl_id else None
            if crawl and crawl.created_by_id:
                username = crawl.created_by.username
        return self.archive_path_for_values(
            fs_version=self.fs_version,
            timestamp=self.timestamp,
            snapshot_id=self.id,
            url=self.url,
            username=username,
            bookmarked_at=self.bookmarked_at,
            created_at=self.created_at,
        )

    @cached_property
    def url_path(self) -> str:
        """URL path matching the current snapshot output_dir layout."""
        if self.fs_version in ("0.9.0", "0.9.1", "0.9.2", "0.9.3", "0.9.4", "0.9.5", "1.0.0"):
            return self.archive_path_from_db

        output_dir = Path(self.output_dir).resolve()
        try:
            rel_users_path = output_dir.relative_to(CONSTANTS.USERS_DIR)
        except ValueError:
            rel_users_path = None

        if rel_users_path:
            parts = rel_users_path.parts
            # Configured users root: <username>/snapshots/<YYYYMMDD>/<domain>/<uuid>/
            if len(parts) >= 5 and parts[1] == CONSTANTS.SNAPSHOTS_DIR_NAME:
                username = parts[0]
                if username == "system":
                    username = "web"
                date_str = parts[2]
                domain = parts[3]
                snapshot_id = parts[4].replace("-", "")
                return f"{username}/{date_str}/{domain}/{snapshot_id}"

        try:
            rel_path = output_dir.relative_to(CONSTANTS.DATA_DIR)
        except ValueError:
            return self.legacy_archive_path

        parts = rel_path.parts
        # New layout: archive/users/<username>/snapshots/<YYYYMMDD>/<domain>/<uuid>/
        if (
            len(parts) >= 7
            and parts[0] == CONSTANTS.ARCHIVE_DIR_NAME
            and parts[1] == CONSTANTS.USERS_DIR_NAME
            and parts[3] == CONSTANTS.SNAPSHOTS_DIR_NAME
        ):
            username = parts[2]
            if username == "system":
                username = "web"
            date_str = parts[4]
            domain = parts[5]
            snapshot_id = parts[6].replace("-", "")
            return f"{username}/{date_str}/{domain}/{snapshot_id}"

        # Previous dev layout: users/<username>/snapshots/<YYYYMMDD>/<domain>/<uuid>/
        if len(parts) >= 6 and parts[0] == "users" and parts[2] == "snapshots":
            username = parts[1]
            if username == "system":
                username = "web"
            date_str = parts[3]
            domain = parts[4]
            snapshot_id = parts[5].replace("-", "")
            return f"{username}/{date_str}/{domain}/{snapshot_id}"

        # Legacy layout: archive/<timestamp>/
        if len(parts) >= 2 and parts[0] == CONSTANTS.ARCHIVE_DIR_NAME:
            return f"{parts[0]}/{parts[1]}"

        return "/".join(parts)

    @cached_property
    def archive_path(self):
        return self.url_path

    @cached_property
    def archive_size(self):
        return int(self.output_size or 0)

    def save_tags(self, tags: Iterable[str] = (), *, created_by: Any = None) -> None:
        from archivebox.core.tag_util import get_or_create_tag

        tag_ids = {get_or_create_tag(tag, created_by=created_by)[0].pk for tag in tags if tag.strip()}
        existing_tag_ids = set(SnapshotTag.objects.filter(snapshot_id=self.pk).values_list("tag_id", flat=True))
        self.remove_tag_ids(existing_tag_ids - tag_ids)
        self.add_tag_ids(tag_ids - existing_tag_ids)

    def finalize_output_metadata(self, *, shared_file=None, cancelled=False):
        """Settle late and shared outputs once after all snapshot writers exit."""
        from archivebox.storage.inventory import finalize_output_files

        root = Path(self.output_dir)
        if root.is_dir():
            return finalize_output_files(self, root, shared_file=shared_file, cancelled=cancelled)

    SERIALIZED_FIELDS: ClassVar[dict[str, str]] = {
        "id": "id",
        "crawl_id": "crawl_id",
        # A copied child may arrive before its parent. Keep the original ID
        # in the shared record so sealing and batch exports agree on the link.
        "parent_snapshot_id": "parent_snapshot_id",
        "folder_id": "folder_id",
        "folder_name": "folder__name",
        "created_by_id": "crawl__created_by_id",
        "created_by_username": "crawl__created_by__username",
        "persona_id": "crawl__persona_id",
        "persona_name": "crawl__persona__name",
        "url": "url",
        "title": "title",
        "bookmarked_at": "bookmarked_at",
        "created_at": "created_at",
        "modified_at": "modified_at",
        "downloaded_at": "downloaded_at",
        "timestamp": "timestamp",
        "depth": "depth",
        "status": "status",
        "fs_version": "fs_version",
        "archive_size": "output_size",
        "output_size": "output_size",
    }

    @classmethod
    def serialize_record(cls, source, tags, *, jsonl=False, include_private_fields=True):
        """Serialize shared metadata from a model or a projected database row.

        Legacy view exports retain tag arrays and omit private fields. JSONL
        records retain comma-separated tags, with redacted config and notes
        unless only metadata was selected.
        """

        def value_at(path: str) -> Any:
            if isinstance(source, Mapping):
                return source[path]
            value = source
            for part in path.split("__"):
                if value is None:
                    return None
                value = getattr(value, part)
            return value

        record = {name: value_at(path) for name, path in cls.SERIALIZED_FIELDS.items()}
        for key in ("id", "crawl_id", "parent_snapshot_id", "folder_id", "persona_id"):
            record[key] = str(record[key]) if record[key] is not None else None
        for key in ("bookmarked_at", "created_at", "modified_at", "downloaded_at"):
            record[key] = record[key].isoformat() if record[key] else None
        record["archive_size"] = record["output_size"] = int(record["output_size"] or 0)
        record["tags"] = tags if isinstance(tags, str) else sorted(tags)
        if jsonl:
            from archivebox.config import VERSION

            record = {"type": "Snapshot", "schema_version": VERSION, **record}
            if not isinstance(record["tags"], str):
                record["tags"] = ",".join(record["tags"])
            if include_private_fields:
                from archivebox.config.common import redact_sensitive_config

                record["config"] = redact_sensitive_config(value_at("config"))
                record["notes"] = value_at("notes")
        return record

    def to_json(self) -> dict:
        """Convert this snapshot to its JSONL record representation."""
        return self.serialize_record(self, self.tags_str(), jsonl=True)

    @staticmethod
    def from_json(record: dict[str, Any], overrides: dict[str, Any] | None = None, queue_for_extraction: bool = True):
        """
        Create/update Snapshot from JSON dict.

        Unified method that handles:
        - ID-based patching: {"id": "...", "title": "new title"}
        - URL-based create/update: {"url": "...", "title": "...", "tags": "..."}
        - Auto-creates Crawl if not provided
        - Optionally queues for extraction

        Args:
            record: Dict with 'url' (for create) or 'id' (for patch), plus other fields
            overrides: Dict with 'crawl', 'snapshot' (parent), 'created_by_id'
            queue_for_extraction: If True, queues extraction (default). If False,
                an explicit record status is applied through the normal lifecycle.

        Returns:
            Snapshot instance or None
        """
        import re

        from django.utils import timezone

        from archivebox.base_models.models import get_or_create_system_user_pk

        config = get_config()

        overrides = overrides or {}
        explicit_status = record.get("status") if not queue_for_extraction else None
        if explicit_status is not None and explicit_status not in Snapshot.StatusChoices.values:
            raise ValueError(f"Invalid snapshot status: {explicit_status}")

        def apply_explicit_status(snapshot):
            if explicit_status == Snapshot.StatusChoices.SEALED:
                snapshot.cancel()
            elif explicit_status == Snapshot.StatusChoices.PAUSED:
                snapshot.pause()
            elif explicit_status in Snapshot.RUNNABLE_STATES:
                if explicit_status == Snapshot.StatusChoices.QUEUED and snapshot.is_paused:
                    snapshot.resume()
                else:
                    snapshot.update_and_requeue(status=explicit_status, retry_at=timezone.now())

        # If 'id' is provided, lookup and patch that specific snapshot
        snapshot_id = record.get("id")
        if snapshot_id:
            try:
                snapshot = Snapshot.objects.get(id=snapshot_id)

                # Generically update all fields present in record
                update_fields = []
                for field_name, value in record.items():
                    # Skip internal fields
                    if field_name in ("id", "type") or (explicit_status is not None and field_name in ("status", "retry_at")):
                        continue

                    # Skip if field doesn't exist on model
                    if not hasattr(snapshot, field_name):
                        continue

                    # Special parsing for date fields
                    if field_name in ("bookmarked_at", "retry_at", "created_at", "modified_at") and value and isinstance(value, str):
                        value = parse_date(value)

                    # Update field if value is provided and different
                    if value is not None and getattr(snapshot, field_name) != value:
                        setattr(snapshot, field_name, value)
                        update_fields.append(field_name)

                if update_fields:
                    snapshot.save(update_fields=update_fields + ["modified_at"])

                apply_explicit_status(snapshot)
                return snapshot
            except Snapshot.DoesNotExist:
                # ID not found, fall through to create-by-URL logic
                pass

        from archivebox.misc.util import fix_url_from_markdown, sanitize_extracted_url

        url = sanitize_extracted_url(fix_url_from_markdown(str(record.get("url") or "").strip()))
        if not url:
            return None

        # Determine or create crawl (every snapshot must have a crawl)
        crawl = overrides.get("crawl")
        parent_snapshot = overrides.get("snapshot")  # Parent snapshot
        created_by_id = overrides.get("created_by_id") or (
            parent_snapshot.created_by.pk if parent_snapshot else get_or_create_system_user_pk()
        )

        import sys

        record_crawl_id = record.get("crawl_id")
        if not crawl and record_crawl_id:
            crawl = Crawl.objects.get(pk=record_crawl_id)
        if record_crawl_id and crawl and str(crawl.id) != str(record_crawl_id):
            rprint(
                f"[yellow]⚠️  Snapshot.from_json crawl mismatch: record has crawl_id={record_crawl_id}, overrides has crawl={crawl.id}[/yellow]",
                file=sys.stderr,
            )

        # If no crawl provided, inherit from parent or auto-create one
        if not crawl:
            if parent_snapshot:
                # Inherit crawl from parent snapshot
                crawl = parent_snapshot.crawl
            else:
                # Auto-create a single-URL crawl
                from archivebox.config import CONSTANTS

                timestamp_str = timezone.now().strftime("%Y-%m-%d__%H-%M-%S")
                sources_file = CONSTANTS.SOURCES_DIR / f"{timestamp_str}__{uuid.uuid4().hex}__auto_crawl.txt"
                sources_file.parent.mkdir(parents=True, exist_ok=True)
                # Concurrent imports on different hosts can share a timestamp.
                atomic_write(str(sources_file), url)

                crawl = Crawl.objects.create(
                    urls=url,
                    max_depth=0,
                    label=f"auto-created for {url[:50]}",
                    created_by_id=created_by_id,
                )
                rprint(f"[red]⚠️  Snapshot.from_json auto-created new crawl {crawl.id} for url={url}[/red]", file=sys.stderr)

        # Snapshot.save copies crawl defaults only on creation. Rediscovery
        # can supply explicit metadata, but must not restore removed defaults.
        tags_raw = record.get("tags", "")
        tag_list = []
        if isinstance(tags_raw, list):
            tag_list.extend(tag.strip() for tag in tags_raw if tag.strip())
        elif tags_raw:
            tag_list.extend(tag.strip() for tag in re.split(config.TAG_SEPARATOR_PATTERN, tags_raw) if tag.strip())
        tag_list = list(dict.fromkeys(tag_list))

        # Check for existing snapshot with same URL in same crawl
        # (URLs can exist in multiple crawls, but should be unique within a crawl).
        # Its IRI/URI spellings (/über vs /%C3%BCber) are the same URL.
        snapshot = Snapshot.objects.filter(url__in=equivalent_urls(url), crawl=crawl).order_by("-created_at").first()

        title = record.get("title")
        timestamp = record.get("timestamp")
        timestamp_for_bookmark = Snapshot._select_best_timestamp(index_timestamp=timestamp, folder_name="")
        try:
            bookmarked_at = parse_date(record.get("bookmarked_at") or timestamp_for_bookmark)
        except (TypeError, ValueError, OSError):
            bookmarked_at = None
        try:
            created_at = parse_date(record.get("created_at"))
        except (TypeError, ValueError, OSError):
            created_at = None

        created = snapshot is None
        if snapshot:
            # Update existing snapshot
            if title and (not snapshot.title or len(title) > len(snapshot.title or "")):
                snapshot.title = title
                snapshot.save(update_fields=["title", "modified_at"])
        else:
            # Create new snapshot
            if timestamp:
                while Snapshot.objects.filter(timestamp=timestamp).exists():
                    timestamp = str(float(timestamp) + 1.0)

            create_kwargs = {
                "url": url,
                "timestamp": timestamp,
                "title": title,
                "crawl": crawl,
            }
            if explicit_status is not None:
                # Persist the initial state before the runner can claim this row.
                create_kwargs["status"] = explicit_status
                create_kwargs["retry_at"] = (
                    None
                    if explicit_status == Snapshot.StatusChoices.SEALED
                    else RETRY_AT_MAX
                    if explicit_status == Snapshot.StatusChoices.PAUSED
                    else timezone.now()
                )
            if "folder_id" in record:
                create_kwargs["folder_id"] = Folder.destination(record["folder_id"])
            if bookmarked_at:
                create_kwargs["bookmarked_at"] = bookmarked_at
            if created_at:
                create_kwargs["created_at"] = created_at
            snapshot = Snapshot.objects.create(**create_kwargs)

        if tag_list:
            # Import is additive. Re-normalizing stored names can resolve a
            # different tag, so only canonicalize the incoming names.
            tag_ids = {Tag.get_or_create_by_name(tag)[0].pk for tag in tag_list}
            existing_tag_ids = SnapshotTag.objects.filter(snapshot_id=snapshot.pk, tag_id__in=tag_ids).values_list("tag_id", flat=True)
            if added_tag_ids := tag_ids.difference(existing_tag_ids):
                snapshot.add_tag_ids(added_tag_ids)

        # Queue for extraction and update additional fields
        update_fields = []

        if queue_for_extraction:
            if snapshot.status != Snapshot.StatusChoices.PAUSED:
                snapshot.status = Snapshot.StatusChoices.QUEUED
                update_fields.append("status")
            snapshot.retry_at = timezone.now()
            update_fields.append("retry_at")

        if "folder_id" in record:
            Folder.move_snapshots(Snapshot.objects.filter(pk=snapshot.pk), record["folder_id"])
            snapshot.refresh_from_db()
        # Update additional fields if provided
        for field_name in ("depth", "parent_snapshot_id", "crawl_id", "bookmarked_at", "created_at", "downloaded_at"):
            value = record.get(field_name)
            if field_name in ("bookmarked_at", "created_at", "downloaded_at") and value and isinstance(value, str):
                value = parse_date(value)
            if value is not None and getattr(snapshot, field_name) != value:
                setattr(snapshot, field_name, value)
                update_fields.append(field_name)

        if update_fields:
            snapshot.save(update_fields=update_fields + ["modified_at"])

        if not created:
            apply_explicit_status(snapshot)
        snapshot.ensure_crawl_symlink()

        return snapshot

    @cached_property
    def live_preview(self):
        return caches["thumbnails"].get(f"live:{self.pk}", (0, "", ""))

    def get_progress_stats(self, *, counts=None, expected=0) -> dict:
        """
        Get progress statistics for this snapshot's archiving process.

        Returns dict with:
            - total: Total number of archive results
            - succeeded: Number of succeeded results
            - failed: Number of failed results
            - running: Number of currently running results
            - pending: Number of pending/queued results
            - percent: Completion percentage (0-100)
            - output_size: Total output size in bytes
            - is_sealed: Whether the snapshot is in a final state
        """
        # A list already has every status from its one page-wide projection.
        # Detail views use indexed counts and include bytes still being written.
        size = self.output_size
        if counts is None:
            results = self.archiveresult_set.all()
            counts = ArchiveResult.status_counts(results, ("succeeded", "failed", "started", "skipped", "noresults"))
            observed = results.count()
            if self.status != self.StatusChoices.SEALED:
                size = results.aggregate(total_size=Sum("output_size"))["total_size"]
        else:
            observed = sum(counts.values())

        # ArchiveResults appear as hooks start. Use the same denominator on
        # the first paint and on refresh, even when only wget has finished.
        total = max(observed, self.live_preview[0] if self.status == "started" else 0, expected)
        completed = counts["succeeded"] + counts["failed"] + counts["skipped"] + counts["noresults"]
        return {
            **{key: counts[key] for key in ("succeeded", "failed", "skipped", "noresults")},
            "total": total,
            "observed_total": observed,
            "running": counts["started"],
            "pending": max(total - completed - counts["started"], 0),
            "percent": int(completed / total * 100) if total else 0,
            "output_size": size or 0,
            "is_sealed": self.status not in ("queued", "started", "paused"),
        }

    def retry_failed_archiveresults(self) -> int:
        """Use failures to select snapshots, then run the full configured capture."""
        # Successful consumers may have seen incomplete inputs. Running the
        # normal schedule keeps parsers, hashes and search in the same order.
        if self.archiveresult_set.filter(status=ArchiveResult.StatusChoices.FAILED).exists():
            return self.archive(overwrite=True)
        return 0

    # =========================================================================
    # URL Helper Properties (migrated from Link schema)
    # =========================================================================

    @cached_property
    def url_hash(self) -> str:
        from hashlib import sha256

        return sha256(self.url.encode()).hexdigest()[:8]

    @cached_property
    def scheme(self) -> str:
        return self.url.split("://")[0]

    @cached_property
    def path(self) -> str:
        parts = self.url.split("://", 1)
        return "/" + parts[1].split("/", 1)[1] if len(parts) > 1 and "/" in parts[1] else "/"

    @cached_property
    def basename(self) -> str:
        return self.path.split("/")[-1]

    @cached_property
    def extension(self) -> str:
        basename = self.basename
        return basename.split(".")[-1] if "." in basename else ""

    @cached_property
    def base_url(self) -> str:
        return f"{self.scheme}://{self.domain}"

    @cached_property
    def is_static(self) -> bool:
        static_extensions = {".pdf", ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".mp4", ".mp3", ".wav", ".webm"}
        return any(self.url.lower().endswith(ext) for ext in static_extensions)

    @cached_property
    def is_archived(self) -> bool:
        cached_is_archived = self.__dict__.get("_is_archived_cached")
        if cached_is_archived is not None:
            return bool(cached_is_archived)

        if self.downloaded_at or self.status == self.StatusChoices.SEALED:
            return True

        # WHY: DB-only. This is rendered per row in list views (snapshot grid);
        # the old fallback stat'd ~10 legacy output paths per unfinished row,
        # each a remote round trip on FUSE-mounted archive storage. A succeeded
        # ArchiveResult is the indexed record of the same fact.
        succeeded = self.archiveresult_set.model.StatusChoices.SUCCEEDED
        prefetched = getattr(self, "_prefetched_objects_cache", {}).get("archiveresult_set")
        if prefetched is not None:
            return any(result.status == succeeded for result in prefetched)
        return self.archiveresult_set.filter(status=succeeded).exists()

    # =========================================================================
    # Date/Time Properties (migrated from Link schema)
    # =========================================================================

    @cached_property
    def bookmarked_date(self) -> str | None:
        if self.bookmarked_at:
            return self._ts_to_date_str(self.bookmarked_at)
        if self.timestamp:
            return str(self.timestamp)
        return None

    @cached_property
    def downloaded_datestr(self) -> str | None:
        return self._ts_to_date_str(self.downloaded_at) if self.downloaded_at else None

    @cached_property
    def archive_dates(self) -> list[datetime]:
        return [result.start_ts for result in self.archiveresult_set.all() if result.start_ts]

    @cached_property
    def oldest_archive_date(self) -> datetime | None:
        dates = self.archive_dates
        return min(dates) if dates else None

    @cached_property
    def newest_archive_date(self) -> datetime | None:
        dates = self.archive_dates
        return max(dates) if dates else None

    @cached_property
    def num_outputs(self) -> int:
        if "num_outputs_cached" in self.__dict__:
            return int(self.num_outputs_cached or 0)

        prefetched_cache = self.__dict__.get("_prefetched_objects_cache", {})
        if "archiveresult_set" in prefetched_cache:
            return sum(1 for result in self.archiveresult_set.all() if result.status == "succeeded")

        return self.archiveresult_set.filter(status="succeeded").count()

    @cached_property
    def num_failures(self) -> int:
        if "num_failures_cached" in self.__dict__:
            return int(self.num_failures_cached or 0)

        prefetched_cache = self.__dict__.get("_prefetched_objects_cache", {})
        if "archiveresult_set" in prefetched_cache:
            return sum(1 for result in self.archiveresult_set.all() if result.status == "failed")

        return self.archiveresult_set.filter(status="failed").count()

    # =========================================================================
    # Output Path Methods (migrated from Link schema)
    # =========================================================================

    def latest_outputs(self, status: str | None = None) -> dict[str, Any]:
        """Get the latest output that each plugin produced"""
        from django.db.models import Q

        from archivebox.plugins.discovery import get_plugins

        latest: dict[str, Any] = {}
        for plugin in get_plugins():
            results = self.archiveresult_set.filter(plugin=plugin)
            if status is not None:
                results = results.filter(status=status)
            # Filter for results with output_files or output_str
            results = results.filter(Q(output_files__isnull=False) | ~Q(output_str="")).order_by("-start_ts")
            result = results.first()
            # Return embed_path() for backwards compatibility
            latest[plugin] = result.embed_path() if result else None
        return latest

    def discover_outputs(
        self,
        include_filesystem_fallback: bool = True,
        archive_results: list["ArchiveResult"] | None = None,
        filesystem_index: dict | None = None,
    ) -> list[dict]:
        """Discover output paths; file availability is not result success.

        Live cards must take succeeded/failed state from ArchiveResult.status.
        A failed hook can leave useful partial files, and hooks/retries share
        plugin directories, so an embeddable path or nonzero size is not proof
        of success. Filesystem discovery also supports portable static exports;
        it must not overwrite or replace the live database's lifecycle facts.

        This includes partial files for browsing. get_html_details_context
        separately admits successful DB results to the output cards.
        """
        from archivebox.misc.util import ts_to_date_str

        ArchiveResult = self.archiveresult_set.model
        snap_dir = Path(self.output_dir) if include_filesystem_fallback else None
        outputs: list[dict] = []
        seen: set[str] = set()

        text_exts = (".json", ".jsonld", ".jsonl", ".txt", ".csv", ".tsv", ".xml", ".yml", ".yaml", ".md", ".log")

        def is_metadata_path(path: str | None) -> bool:
            lower = (path or "").lower()
            return lower.endswith(text_exts)

        def is_compact_path(path: str | None) -> bool:
            lower = (path or "").lower()
            return lower.endswith(text_exts)

        if snap_dir is not None and filesystem_index is not None and not filesystem_index:
            filesystem_index.update(ArchiveResult._scan_output_file_map(snap_dir))
        hashes_index = filesystem_index if filesystem_index is not None else (self.hashes_index if include_filesystem_fallback else {})
        if snap_dir is not None and not hashes_index and filesystem_index is None:
            hashes_index = ArchiveResult._scan_output_file_map(snap_dir)
        results = archive_results if archive_results is not None else self.archiveresult_set.all().order_by("start_ts")
        for result in results:
            output_file_map = result.output_file_map()
            embed_path = result.embed_path_db(output_file_map=output_file_map)
            if include_filesystem_fallback and embed_path not in hashes_index:
                from archivebox.plugins.discovery import plugin_output_is_text

                raw_output = "" if plugin_output_is_text(result.plugin) else str(result.output_str or "")
                embed_path = raw_output if raw_output in hashes_index else None
            if not embed_path and include_filesystem_fallback:
                prefix = f"{result.plugin}/"
                plugin_files = {path.removeprefix(prefix): meta for path, meta in hashes_index.items() if path.startswith(prefix)}
                fallback = ArchiveResult._fallback_output_file_path(list(plugin_files), result.plugin, plugin_files)
                embed_path = f"{prefix}{fallback}" if fallback else None
            if not embed_path or embed_path.strip() in (".", "/", "./"):
                continue
            size = (
                result.output_size
                or sum(result._coerce_output_file_size(metadata.get("size")) for metadata in output_file_map.values())
                or hashes_index.get(embed_path, {}).get("size")
                or 0
            )
            outputs.append(
                {
                    "name": result.plugin,
                    "path": embed_path,
                    "ts": ts_to_date_str(result.end_ts),
                    "size": size or 0,
                    "is_metadata": is_metadata_path(embed_path),
                    "is_compact": is_compact_path(embed_path),
                    "result": result,
                },
            )
            seen.add(result.plugin)

        if hashes_index and snap_dir is not None:
            grouped_hash_outputs: dict[str, dict[str, dict[str, Any]]] = {}
            ignored_roots = {"index.html", "index.json", "index.jsonl", "favicon.ico", "warc", "hashes"}
            for rel_path, meta in hashes_index.items():
                parts = Path(rel_path).parts
                if len(parts) < 2:
                    continue
                root = parts[0]
                if root.startswith(".") or root in seen or root in ignored_roots:
                    continue
                child_path = str(Path(*parts[1:]))
                grouped_hash_outputs.setdefault(root, {})[child_path] = meta

            fallback_ts = ts_to_date_str(self.downloaded_at or self.created_at)
            for root, root_entries in grouped_hash_outputs.items():
                fallback_path = ArchiveResult._fallback_output_file_path(list(root_entries.keys()), root, root_entries)
                if not fallback_path or not (snap_dir / root / fallback_path).exists():
                    continue
                outputs.append(
                    {
                        "name": root,
                        "path": f"{root}/{fallback_path}",
                        "ts": fallback_ts,
                        "size": sum(int(meta.get("size") or 0) for meta in root_entries.values() if not meta.get("is_dir")),
                        "is_metadata": is_metadata_path(fallback_path),
                        "is_compact": is_compact_path(fallback_path),
                        "result": None,
                    },
                )
                seen.add(root)

        if not include_filesystem_fallback:
            return outputs

        embeddable_exts = {
            "html",
            "htm",
            "mhtml",
            "mht",
            "pdf",
            "txt",
            "md",
            "json",
            "jsonl",
            "csv",
            "tsv",
            "png",
            "jpg",
            "jpeg",
            "gif",
            "webp",
            "svg",
            "ico",
            "mp4",
            "webm",
            "mp3",
            "opus",
            "ogg",
            "wav",
        }

        for path, metadata in hashes_index.items():
            entry = Path(path)
            if len(entry.parts) != 1 or entry.name in ("index.html", "index.json", "favicon.ico"):
                continue
            if entry.suffix.lstrip(".").lower() not in embeddable_exts or entry.stem in seen:
                continue
            outputs.append(
                {
                    "name": entry.stem,
                    "path": path,
                    "ts": ts_to_date_str(self.downloaded_at or self.created_at),
                    "size": metadata.get("size", 0),
                    "is_metadata": is_metadata_path(path),
                    "is_compact": is_compact_path(path),
                    "result": None,
                },
            )
            seen.add(entry.stem)

        return outputs

    # =========================================================================
    # Serialization Methods
    # =========================================================================

    @property
    def static_archive_path(self) -> str:
        """Snapshot output path relative to the data root, for portable exports."""
        try:
            return Path(self.output_dir).relative_to(CONSTANTS.DATA_DIR).as_posix()
        except ValueError:
            return Path(self.output_dir).as_posix()

    def to_dict(self, extended: bool = False, static_export: bool = False) -> dict[str, Any]:
        """Convert Snapshot to a dictionary (replacement for Link._asdict())"""
        from archivebox.core.routes_util import build_snapshot_detail_url, build_snapshot_index_path

        result = {
            "TYPE": "core.models.Snapshot",
            **self.serialize_record(self, [tag.name for tag in self.tags.all()]),
            "retry_at": self.retry_at.isoformat() if self.retry_at else None,
            # Computed properties
            "domain": self.domain,
            "scheme": self.scheme,
            "base_url": self.base_url,
            "path": self.path,
            "basename": self.basename,
            "extension": self.extension,
            "is_static": self.is_static,
            "is_archived": self.is_archived,
            "archive_path": self.static_archive_path if static_export else self.archive_path_from_db,
            "archive_url": (
                build_snapshot_index_path(self.static_archive_path, prefix="./") if static_export else build_snapshot_detail_url(self)
            ),
            "output_dir": self.output_dir,
            "link_dir": self.output_dir,  # backwards compatibility alias
            "bookmarked_date": self.bookmarked_date,
            "downloaded_datestr": self.downloaded_datestr,
            "num_outputs": self.num_outputs,
            "num_failures": self.num_failures,
        }
        return result

    def to_json_str(self, indent: int = 4) -> str:
        """Convert to JSON string (legacy method, use to_json() for dict)"""
        return to_json(self.to_dict(extended=True), indent=indent)

    def to_csv(self, cols: list[str] | None = None, separator: str = ",", ljust: int = 0) -> str:
        """Convert to CSV string"""
        data = self.to_dict()
        cols = cols or ["timestamp", "is_archived", "url"]
        invalid_cols = [col for col in dict.fromkeys(cols) if col not in data]
        if invalid_cols:
            supported_cols = ", ".join(sorted(data))
            raise ValueError(f"Invalid CSV field(s): {', '.join(invalid_cols)}\nSupported CSV fields: {supported_cols}")
        import csv
        from io import StringIO

        output = StringIO(newline="")
        values = [
            to_json(data[col], indent=None)
            if isinstance(data[col], (dict, list, tuple))
            else str(data[col])
            if data[col] is not None
            else ""
            for col in cols
        ]
        csv.writer(output, delimiter=separator, lineterminator="\n").writerow([value.ljust(ljust) for value in values])
        return output.getvalue().removesuffix("\n")

    def write_json_details(self, out_dir: Path | str | None = None) -> None:
        """Write JSON index file for this snapshot to its output directory"""
        output_dir = Path(out_dir) if out_dir is not None else self.output_dir
        path = output_dir / CONSTANTS.JSON_INDEX_FILENAME
        atomic_write(str(path), self.to_dict(extended=True, static_export=True))

    def get_html_details_context(
        self,
        request=None,
        *,
        static_export_dir: Path | None = None,
        discover_files: bool = False,
    ) -> dict[str, Any]:
        """Build the context for served and on-disk snapshot pages.

        OUTER SNAPSHOT PAGE — DB ONLY. Use the already loaded result metadata.
        No archive I/O, remote lookups or per-card queries on the initial GET.
        Cards own their data requests. Explicit discovery and export run separately.
        """
        from archivebox.config.common import get_request_config
        from archivebox.core.middleware import admin_login_hint
        from archivebox.core.permissions import discoverable_snapshots_queryset, get_snapshot_permissions, render_permission_icon
        from django_tag_editor.tag_colors import tag_color_style
        from archivebox.misc.logging_util import printable_filesize
        from archivebox.progressmonitor.views import progress_endpoint
        from archivebox.plugins.discovery import get_snapshot_role_names
        from archivebox.plugins.output_groups import OUTPUT_GROUPS, order_snapshot_outputs, plugin_card_is_hidden, plugin_output_sizes

        runtime_config = get_request_config(request) if request is not None else get_config()
        self._runtime_config = runtime_config
        snapshot_permissions = get_snapshot_permissions(self)
        archive_results = list(self.archiveresult_set.all().order_by("start_ts"))
        # WHY: cards, sizes and folder links share these freshly loaded rows.
        # Normalize once per render, as list views do, without caching live
        # runner-owned results or keeping metadata across subsequent renders.
        output_files = {}
        for result in archive_results:
            result._render_output_file_map = result.output_file_map()
            if result.status == ArchiveResult.StatusChoices.SUCCEEDED:
                for key, metadata in result._render_output_file_map.items():
                    if path := result.output_file_path(key):
                        output_files[path] = {**metadata, "plugin": result.plugin}
        tags = list(self.tags.all())
        self._admin_archiveresults = archive_results
        self._tags_str_cached = ",".join(sorted(tag.name for tag in tags))
        self.num_outputs_cached = sum(result.status == ArchiveResult.StatusChoices.SUCCEEDED for result in archive_results)
        self.num_failures_cached = sum(result.status == ArchiveResult.StatusChoices.FAILED for result in archive_results)
        # WHY: the same Snapshot can render again after a hook finishes. Refresh
        # the cached properties as well as their precomputed count inputs.
        vars(self).pop("num_outputs", None)
        vars(self).pop("num_failures", None)

        # Static exports must reflect files that still exist even when the
        # saved hash manifest is incomplete or stale.
        filesystem_index = {} if discover_files else None
        if static_export_dir is not None:
            # The export materializes authorized links. Scanning the original
            # tree skips those links and drops their cards from the offline UI.
            filesystem_index = ArchiveResult._scan_output_file_map(static_export_dir)
            filesystem_index = {name: meta for name, meta in filesystem_index.items() if not name.startswith("_archivebox/")}
        # Live discovery (every detail-page view) of a sealed snapshot reads its
        # hashes manifest instead of walking the output dir, which on remote
        # archive storage stat'd every captured file per view.
        if discover_files and static_export_dir is None and self.status == self.StatusChoices.SEALED and self.hashes_index:
            filesystem_index = dict(self.hashes_index)
        outputs = [
            output
            for output in self.discover_outputs(
                include_filesystem_fallback=static_export_dir is not None or filesystem_index is not None,
                archive_results=archive_results,
                filesystem_index=filesystem_index,
            )
            if (output.get("size") or 0) > 0
            and not plugin_card_is_hidden(str(output.get("name") or ""))
            # Files left by failed/started/noresults hooks remain browsable,
            # but only the DB can authorize a successful live output card.
            and (
                output["result"].status == ArchiveResult.StatusChoices.SUCCEEDED
                if output.get("result") is not None
                else static_export_dir is not None
            )
        ]
        if static_export_dir is not None:

            def static_output_exists(output: dict[str, Any]) -> bool:
                raw_path = str(output.get("path") or "")
                if not raw_path:
                    return False
                output_path = Path(raw_path)
                return not output_path.is_absolute() and ".." not in output_path.parts and (static_export_dir / output_path).exists()

            outputs = [output for output in outputs if static_output_exists(output)]
            # A snapshot's index.jsonl is a manifest, not another captured
            # output card. Preserve it as the preview fallback only when the
            # manifest is the snapshot's sole available output.
            if any(output.get("path") != "index.jsonl" for output in outputs):
                outputs = [output for output in outputs if output.get("path") != "index.jsonl"]
        outputs_by_name: dict[str, dict[str, Any]] = {}
        result_ids_by_name: dict[str, list[str]] = {}
        for output in outputs:
            if output.get("result"):
                result_ids_by_name.setdefault(output["name"], []).append(str(output["result"].id))
            current = outputs_by_name.get(output["name"])
            if current is None or (output.get("size") or 0) > (current.get("size") or 0):
                outputs_by_name[output["name"]] = output
        # Multiple hooks can report the same files; count each path once per
        # plugin. Retain every result ID for the existing delete action.
        output_sizes = plugin_output_sizes(archive_results)
        for name, output in outputs_by_name.items():
            output["result_ids"] = ",".join(result_ids_by_name.get(name, ()))
            result = output.get("result")
            output_path = str(output["path"])
            # Discovery already resolved this card's path from its manifest.
            # Folder links need only its plugin root or legacy parent folder.
            output["folder_path"] = (
                result.plugin if result is not None and output_path.startswith(f"{result.plugin}/") else str(Path(output_path).parent)
            )
            if output["folder_path"] == ".":
                output["folder_path"] = ""
            if name in output_sizes:
                output["size"] = output_sizes[name]

        hash_index = filesystem_index if filesystem_index is not None else (self.hashes_index if static_export_dir is not None else {})
        loose_items, failed_items = self.get_detail_page_auxiliary_items(
            outputs,
            archive_results=archive_results,
            hashes_index=hash_index,
        )
        ordered_outputs = order_snapshot_outputs(list(outputs_by_name.values()), config=runtime_config)
        best_result = ordered_outputs[0] if ordered_outputs else {"path": "about:blank", "result": None}
        # The first preview can be an image. Keep its preference independent
        # of the HTML for the original URL and the order of the output cards.
        best_result = next(
            (outputs_by_name[name] for name in get_snapshot_role_names("initial_preview") if name in outputs_by_name),
            best_result,
        )

        archive_dates = [result.start_ts for result in archive_results if result.start_ts]
        output_size = sum(int(output.get("size") or 0) for output in ordered_outputs)
        has_outputs = bool(ordered_outputs)
        snapshot_status = str(self.status or "").lower()
        status_label_by_state = {
            "queued": ("queued", "info"),
            "started": ("running", "warning"),
            "paused": ("paused", "default"),
            "sealed": ("sealed", "default"),
        }
        if has_outputs:
            status_label, status_color = "archived", "success"
        else:
            status_label, status_color = status_label_by_state.get(snapshot_status, ("not yet archived", "danger"))

        related_snapshots = list(
            discoverable_snapshots_queryset(request, type(self).objects.filter(url=self.url).exclude(id=self.id))
            .select_related("crawl__created_by")
            .only(
                "id",
                "url",
                "timestamp",
                "fs_version",
                "bookmarked_at",
                "created_at",
                "downloaded_at",
                "output_size",
                "crawl__created_by__username",
            )
            .order_by("-bookmarked_at", "-created_at", "-timestamp"),
        )
        url_snapshots = [*related_snapshots, self]
        url_snapshots.sort(
            key=lambda snapshot: snapshot.bookmarked_at or snapshot.created_at or snapshot.downloaded_at or timezone.now(),
            reverse=True,
        )
        related_years_map: dict[int, list[Snapshot]] = {}
        for snapshot in url_snapshots:
            snapshot_date = snapshot.bookmarked_at or snapshot.created_at or snapshot.downloaded_at
            if snapshot_date:
                related_years_map.setdefault(snapshot_date.year, []).append(snapshot)
        related_years: list[dict[str, Any]] = []
        for year, snapshots in related_years_map.items():
            snapshots.sort(
                key=lambda snapshot: snapshot.bookmarked_at or snapshot.created_at or snapshot.downloaded_at or timezone.now(),
                reverse=True,
            )
            related_years.append(
                {
                    "year": year,
                    "latest": snapshots[0],
                    "snapshots": snapshots,
                    "selected_date": (self.bookmarked_at or self.created_at or self.downloaded_at) if self in snapshots else None,
                },
            )
        related_years.sort(key=lambda item: item["year"])

        warc_path = next(
            (rel_path for rel_path in hash_index if rel_path.startswith("warc/") and ".warc" in Path(rel_path).name),
            "warc/",
        )
        return {
            "id": str(self.id),
            "snapshot_id": str(self.id),
            "progress_endpoint": progress_endpoint("snapshot", self.id) if request is not None else "",
            "progress_auto_expand": snapshot_status in {"queued", "started", "paused"},
            "url": self.url,
            "archive_path": self.archive_path_from_db,
            "title": htmldecode(
                self.resolved_title or (self.base_url if has_outputs or snapshot_status == "sealed" else "Not yet archived..."),
            ),
            "extension": self.extension or "html",
            "tags": self.tags_str() or "untagged",
            "size": printable_filesize(output_size) if output_size else "—",
            "status": status_label,
            "status_color": status_color,
            "snapshot_state": snapshot_status,
            "has_outputs": has_outputs,
            "has_capture_record": bool(self.downloaded_at or archive_results or self.output_size),
            "snapshot_permissions": snapshot_permissions,
            "snapshot_permissions_icon": render_permission_icon(snapshot_permissions),
            "bookmarked_date": self.bookmarked_date,
            "downloaded_datestr": self.downloaded_datestr,
            "num_outputs": self.num_outputs,
            "num_failures": self.num_failures,
            "oldest_archive_date": ts_to_date_str(min(archive_dates) if archive_dates else None),
            "warc_path": warc_path,
            "archiveresults": ordered_outputs,
            "archive_results": archive_results if static_export_dir is not None else (),
            "STATIC_EXPORT_FILES": filesystem_index if static_export_dir is not None else None,
            "output_dir": str(static_export_dir or self.output_dir),
            "output_files": output_files,
            "primary_preview_plugins": get_snapshot_role_names("primary_preview"),
            "output_groups": [{"id": group_id, "label": label} for group_id, label in OUTPUT_GROUPS],
            "best_result": best_result,
            "preview_screenshot": next(
                (outputs_by_name[name] for name in get_snapshot_role_names("primary_preview") if name in outputs_by_name),
                None,
            ),
            "snapshot": self,
            "CONFIG": runtime_config,
            "url_snapshots": url_snapshots,
            "related_years": related_years,
            "loose_items": loose_items,
            "failed_items": failed_items,
            # Snapshot detail and discovered cards share one presentation bit.
            # The admin destination checks the real session and object permissions.
            "admin_login_hint": static_export_dir is None and admin_login_hint(request),
            "title_tags": [{"name": tag.name, "style": tag_color_style(tag.name)} for tag in sorted(tags, key=lambda tag: tag.name)],
            "STATIC_EXPORT": static_export_dir is not None,
            "STATIC_EXPORT_DIR": static_export_dir,
        }

    def write_html_details(
        self,
        out_dir: Path | str | None = None,
        *,
        export_root: Path | None = None,
        exported_ids: set[str] | None = None,
        preview_paths: dict | None = None,
        player_files: dict[str, str] | None = None,
    ) -> dict:
        """Write the detail page and return its rendered cards for the collection index."""
        from django.template.loader import render_to_string

        output_dir = Path(out_dir) if out_dir is not None else self.output_dir
        output_dir.mkdir(parents=True, exist_ok=True)
        from archivebox.core.templatetags.core_tags import write_static_ui_assets

        write_static_ui_assets(export_root or CONSTANTS.DATA_DIR)
        context = self.get_html_details_context(static_export_dir=output_dir)
        if export_root is not None:
            context["STATIC_EXPORT_ROOT"] = export_root
            if exported_ids is not None:
                context["url_snapshots"] = [item for item in context["url_snapshots"] if str(item.pk) in exported_ids]
                context["related_years"] = [
                    {**year, "snapshots": [item for item in year["snapshots"] if str(item.pk) in exported_ids]}
                    for year in context["related_years"]
                    if any(str(item.pk) in exported_ids for item in year["snapshots"])
                ]
                for year in context["related_years"]:
                    year["latest"] = year["snapshots"][0]
            manifest = output_dir / CONSTANTS.JSONL_INDEX_FILENAME
            manifest.write_text(to_json(self.to_dict(extended=True, static_export=True), indent=None) + "\n")
        # list --html also needs working cards, but writes beside the originals.
        # Only a separate export may replace the snapshot's own JSONL manifest.
        if export_root is not None or output_dir == self.output_dir:
            from archivebox.core.templatetags.core_tags import write_static_plugin_previews

            context["STATIC_PREVIEW_PATHS"] = dict(preview_paths or {})
            write_static_plugin_previews(context, player_files=player_files)
        rendered_html = render_to_string("core/snapshot.html", context)
        atomic_write(str(output_dir / CONSTANTS.HTML_INDEX_FILENAME), rendered_html)
        return context.get("STATIC_CARD_PATHS", {})

    # =========================================================================
    # Helper Methods
    # =========================================================================

    def get_detail_page_auxiliary_items(
        self,
        outputs: list[dict] | None = None,
        archive_results: list["ArchiveResult"] | None = None,
        hashes_index: dict[str, dict[str, Any]] | None = None,
    ) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
        if outputs is None:
            outputs = self.discover_outputs(include_filesystem_fallback=True)
        accounted_entries: set[str] = set()
        for output in outputs:
            output_name = str(output.get("name") or "")
            if output_name:
                accounted_entries.add(output_name)
            output_path = str(output.get("path") or "")
            if not output_path:
                continue
            parts = Path(output_path).parts
            if parts:
                accounted_entries.add(parts[0])

        ignore_names = {".DS_Store", "index.html", "index.json", "index.jsonl", "favicon.ico"}
        loose_items: list[dict[str, object]] = []
        hashes_index = self.hashes_index if hashes_index is None else hashes_index
        if hashes_index:
            grouped: dict[str, dict[str, Any]] = {}
            for rel_path, meta in hashes_index.items():
                parts = Path(rel_path).parts
                if not parts:
                    continue
                root = parts[0]
                if root.startswith(".") or root in ignore_names or root in accounted_entries:
                    continue
                entry = grouped.setdefault(
                    root,
                    {
                        "name": root,
                        "path": root,
                        "is_dir": len(parts) > 1 or bool(meta.get("is_dir")),
                        "size": 0,
                    },
                )
                entry["is_dir"] = bool(entry.get("is_dir")) or len(parts) > 1 or bool(meta.get("is_dir"))
                entry["size"] = int(entry.get("size") or 0) + int(meta.get("size") or 0)
            loose_items = sorted(grouped.values(), key=lambda item: str(item["name"]).lower())

        ArchiveResult = self.archiveresult_set.model
        failed_items: list[dict[str, object]] = []
        seen_failed: set[str] = set()
        results = archive_results if archive_results is not None else self.archiveresult_set.all().order_by("start_ts")
        for result in results:
            if result.status != ArchiveResult.StatusChoices.FAILED:
                continue
            root = str(result.plugin or "").strip()
            if not root or root in seen_failed:
                continue
            seen_failed.add(root)
            failed_items.append(
                {
                    "name": f"{get_plugin_name(root)} ({result.status})",
                    "path": root,
                    "is_dir": True,
                    "size": int(result.output_size or 0),
                },
            )

        return loose_items, failed_items

    @staticmethod
    def _ts_to_date_str(dt: datetime | None) -> str | None:
        return dt.strftime("%Y-%m-%d %H:%M:%S") if dt else None


class ArchiveResultQuerySet(PagedQuerySet):
    def update(self, **kwargs):
        from archivebox.api.webhook_events import track_lifecycle_update
        from archivebox.api.webhook_membership import track_membership

        with track_lifecycle_update(self, kwargs), track_membership(lambda: self.values_list("snapshot_id", flat=True)):
            return super().update(**kwargs)

    def bulk_create(self, objs, *args, **kwargs):
        from archivebox.api.webhook_membership import track_membership

        objs = list(objs)
        with track_membership(lambda: [obj.snapshot_id for obj in objs]):
            return super().bulk_create(objs, *args, **kwargs)


class ArchiveResult(ModelWithDeleteAfter, ModelWithOutputDir, ModelWithNotes):
    emoji: str = "📦"
    objects = ArchiveResultQuerySet.as_manager()

    class StatusChoices(models.TextChoices):
        QUEUED = "queued", "Queued"
        STARTED = "started", "Started"
        PAUSED = "paused", "Paused"
        BACKOFF = "backoff", "Waiting to retry"
        SUCCEEDED = "succeeded", "Succeeded"
        FAILED = "failed", "Failed"
        SKIPPED = "skipped", "Skipped"
        NORESULTS = "noresults", "No Results"

    INITIAL_STATE = StatusChoices.QUEUED
    ACTIVE_STATE = StatusChoices.STARTED
    FINAL_STATES = (
        StatusChoices.SUCCEEDED,
        StatusChoices.FAILED,
        StatusChoices.SKIPPED,
        StatusChoices.NORESULTS,
    )
    FINAL_OR_ACTIVE_STATES = (*FINAL_STATES, ACTIVE_STATE)
    delete_after_final_statuses = FINAL_STATES

    @classmethod
    def normalize_status(cls, status: str | None) -> str:
        return {
            "success": cls.StatusChoices.SUCCEEDED,
            "succeded": cls.StatusChoices.SUCCEEDED,
            "succeeded": cls.StatusChoices.SUCCEEDED,
            "failed": cls.StatusChoices.FAILED,
            "skipped": cls.StatusChoices.SKIPPED,
            "noresults": cls.StatusChoices.NORESULTS,
            "queued": cls.StatusChoices.QUEUED,
            "started": cls.StatusChoices.STARTED,
            "paused": cls.StatusChoices.PAUSED,
            "backoff": cls.StatusChoices.BACKOFF,
        }.get(str(status or "").strip().lower(), cls.StatusChoices.FAILED)

    @classmethod
    def get_or_create_by_hook(
        cls,
        snapshot: Snapshot,
        plugin: str,
        hook_name: str,
        *,
        defaults: Mapping[str, Any] | None = None,
    ) -> tuple["ArchiveResult", bool]:
        lookup = {"snapshot": snapshot, "plugin": plugin, "hook_name": hook_name}
        result = cls.objects.filter(**lookup).first()
        if result:
            return result, False
        return cls.create_by_hook(snapshot, plugin, hook_name, defaults=defaults)

    @classmethod
    def create_by_hook(
        cls,
        snapshot: Snapshot,
        plugin: str,
        hook_name: str,
        *,
        defaults: Mapping[str, Any] | None = None,
        hook_subscribed: bool | None = None,
    ) -> tuple["ArchiveResult", bool]:
        # Callers already checked for this hook. Only a concurrent insert
        # requires another lookup, and the winner keeps its durable identity.
        lookup = {"snapshot": snapshot, "plugin": plugin, "hook_name": hook_name}
        try:
            result = cls(**lookup, **(defaults or {}))
            result.save(force_insert=True, hook_subscribed=hook_subscribed)
            return result, True
        except IntegrityError:
            result = cls.objects.filter(**lookup).first()
            if result is None:
                raise
            return result, False

    @staticmethod
    def output_files_upload_complete(output_files: dict[str, dict[str, Any]]) -> bool:
        if not output_files:
            return False
        for metadata in output_files.values():
            upload = metadata.get("upload") if isinstance(metadata, dict) else None
            if isinstance(upload, dict) and upload.get("chunked") and not upload.get("complete"):
                return False
        return True

    @classmethod
    def get_plugin_choices(cls):
        """Get plugin choices from discovered hooks (for forms/admin)."""
        plugins = [get_plugin_name(e) for e in get_plugins()]
        return tuple((e, e) for e in plugins)

    @classmethod
    def snapshot_count_subquery(cls, *, status: str | None = None, outer_ref: str = "pk") -> QuerySet:
        """Return a scalar subquery counting ArchiveResults for one outer Snapshot.

        Use this instead of filtered join aggregates for per-row Snapshot counts:
        the scalar form lets SQLite probe the covering ``(snapshot_id, status)``
        or ``(status, snapshot_id)`` indexes once per visible Snapshot row,
        instead of joining and grouping the whole candidate Snapshot queryset.
        """
        qs = cls.objects.filter(snapshot_id=models.OuterRef(outer_ref))
        if status is not None:
            qs = qs.filter(status=status)
        # OuterRef already fixes the snapshot. A constant grouping key lets
        # Django emit scalar COUNT(*) with no per-row UUID grouping. This
        # returns zero even when the index probe finds no matching hooks.
        return qs.order_by().values(_group=Value(1)).annotate(count=models.Count("*")).values("count")

    @classmethod
    def snapshot_half_count_subquery(cls, *, outer_ref: str = "snapshot_id") -> QuerySet:
        return (
            cls.objects.filter(snapshot_id=models.OuterRef(outer_ref))
            .order_by()
            .values("snapshot_id")
            .annotate(half=models.Count("*") / models.Value(2))
            .values("half")
        )

    @classmethod
    def snapshot_count_expr(cls, *, status: str | None = None, outer_ref: str = "pk"):
        return models.Subquery(cls.snapshot_count_subquery(status=status, outer_ref=outer_ref), output_field=models.IntegerField())

    @classmethod
    def status_counts(cls, queryset: QuerySet | None = None, statuses: Iterable[str] | None = None) -> dict[str, int]:
        """Count requested statuses with separate indexed COUNT probes."""
        qs = queryset if queryset is not None else cls.objects.all()
        return {status: qs.filter(status=status).count() for status in (statuses or cls.StatusChoices.values)}

    @classmethod
    def snapshot_ids_with_majority_status(cls, status: str | Iterable[str]) -> QuerySet:
        """Return Snapshot IDs where more than half of ArchiveResults have ``status``.

        Start from ArchiveResult.status for every majority-status filter. The
        ``(status, snapshot_id)`` index keeps the plan predictable even when a
        user's collection has an unusual status distribution.
        """
        statuses = tuple(status) if not isinstance(status, str) else (status,)
        total_half = UngroupedSubquery(cls.snapshot_half_count_subquery(outer_ref="snapshot_id"), output_field=models.IntegerField())
        return (
            cls.objects.filter(status__in=statuses)
            .order_by()
            .values("snapshot_id")
            .annotate(
                matching_results=models.Count("*"),
                total_half=total_half,
            )
            .filter(matching_results__gt=models.F("total_half"))
            .values("snapshot_id")
        )

    # UUID primary key (migrated from integer in 0029)
    id = CompactUUIDField(primary_key=True, default=uuid7, editable=False, unique=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    modified_at = models.DateTimeField(auto_now=True)

    snapshot: Snapshot = models.ForeignKey(Snapshot, on_delete=models.CASCADE)  # type: ignore
    # No choices= constraint - plugin names come from plugin system and can be any string
    plugin = models.CharField(max_length=32, blank=False, null=False, db_index=True, default="")
    hook_name = models.CharField(
        max_length=255,
        blank=True,
        default="",
        db_index=True,
        help_text="Full filename of the hook that executed (e.g., on_Snapshot__50_wget.py)",
    )

    # Process FK - tracks execution details (cmd, pwd, stdout, stderr, etc.)
    # Added POST-v0.9.0, will be added in a separate migration
    process = models.OneToOneField(
        "machine.Process",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="archiveresult",
        help_text="Process execution details for this archive result",
    )

    # New output fields (replacing old 'output' field)
    output_str = models.TextField(blank=True, default="", help_text="Human-readable output summary")
    output_json = models.JSONField(null=True, blank=True, default=None, help_text="Structured metadata (headers, redirects, etc.)")
    output_files = models.JSONField(default=dict, help_text="Dict of {relative_path: {metadata}}")
    output_size = models.BigIntegerField(default=0, help_text="Total bytes of all output files")
    output_mimetypes = models.CharField(max_length=512, blank=True, default="", help_text="CSV of mimetypes sorted by size")

    start_ts = models.DateTimeField(default=None, null=True, blank=True)
    end_ts = models.DateTimeField(default=None, null=True, blank=True)

    status = models.CharField(max_length=16, choices=StatusChoices.choices, default=StatusChoices.QUEUED, db_index=True)
    retry_at = models.DateTimeField(default=None, null=True, blank=True, db_index=True)
    notes = models.TextField(blank=True, null=False, default="")
    # output_dir is computed via @property from snapshot.output_dir / plugin

    _replay_primary_files: str
    _render_embed_path: str | None
    snapshot_id: uuid.UUID
    process_id: uuid.UUID | None

    class Meta(
        ModelWithDeleteAfter.Meta,
        ModelWithOutputDir.Meta,
        ModelWithNotes.Meta,
    ):
        app_label = "core"
        verbose_name = "Archive Result"
        verbose_name_plural = "Archive Results"
        indexes = [
            models.Index(fields=["snapshot", "status"], name="archiveresult_snap_status_idx"),
            models.Index(fields=["status", "snapshot"], name="archiveresult_status_snap_idx"),
            models.Index(fields=["-start_ts", "-id"], name="archiveresult_start_idx"),
        ]
        constraints = [
            models.UniqueConstraint(fields=["snapshot", "plugin", "hook_name"], name="unique_archiveresult_per_snapshot_hook"),
        ]

    def __str__(self):
        return f"[{self.id}] {self.snapshot.url[:64]} -> {self.plugin}"

    @staticmethod
    def _format_output_line_for_display(line: str) -> str:
        raw_line = str(line or "")
        stripped = raw_line.strip()
        if not stripped or "://" in stripped or not stripped.startswith(("/", "~/")):
            return raw_line
        try:
            data_dir = CONSTANTS.DATA_DIR.expanduser().resolve(strict=False)
            rel_path = Path(stripped).expanduser().resolve(strict=False).relative_to(data_dir)
        except (OSError, ValueError):
            return raw_line
        return f"{raw_line[: len(raw_line) - len(raw_line.lstrip())]}./{rel_path}{raw_line[len(raw_line.rstrip()) :]}"

    def output_str_for_display(self) -> str:
        return "\n".join(self._format_output_line_for_display(line) for line in str(self.output_str or "").splitlines())

    def get_delete_after_config_value(self):
        snapshot = self.snapshot
        from archivebox.config.common import resolve_delete_after_config_value

        return resolve_delete_after_config_value(snapshot.config, snapshot.crawl.config)

    @classmethod
    def missing_delete_at_candidates(cls):
        return (
            cls.objects.filter(delete_at__isnull=True)
            .filter(Q(snapshot__config__has_key="DELETE_AFTER") | Q(snapshot__crawl__config__has_key="DELETE_AFTER"))
            .select_related("snapshot__crawl")
            .only("id", "created_at", "delete_at", "snapshot__config", "snapshot__crawl__config")
        )

    @property
    def created_by(self):  # ty: ignore[incompatible-property-override]  # Ownership comes from the crawl instead of a local FK.
        """Convenience property to access the user who created this archive result via its snapshot's crawl."""
        return self.snapshot.crawl.created_by

    def to_json(self, *, snapshot_output_dir: Path | None = None) -> dict:
        """
        Convert ArchiveResult model instance to a JSON-serializable dict.
        """
        from archivebox.config import VERSION

        process = self.process_record
        pwd = (
            process.pwd
            if process and process.pwd
            else str((snapshot_output_dir / self.plugin) if snapshot_output_dir is not None else self.output_dir)
        )
        cmd = process.cmd if process else []
        cmd_version = process.cmd_version if process else ""

        record = {
            "type": "ArchiveResult",
            "schema_version": VERSION,
            "id": str(self.id),
            "snapshot_id": str(self.snapshot_id),
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "modified_at": self.modified_at.isoformat() if self.modified_at else None,
            "plugin": self.plugin,
            "hook_name": self.hook_name,
            "status": self.status,
            "output_str": self.output_str,
            "start_ts": self.start_ts.isoformat() if self.start_ts else None,
            "end_ts": self.end_ts.isoformat() if self.end_ts else None,
        }
        # Include optional fields if set
        if self.output_json:
            record["output_json"] = self.output_json
        if self.output_files:
            record["output_files"] = self.output_files
        if self.output_size:
            record["output_size"] = self.output_size
        if self.output_mimetypes:
            record["output_mimetypes"] = self.output_mimetypes
        if pwd:
            record["pwd"] = pwd
        if cmd:
            record["cmd"] = cmd
        if cmd_version:
            record["cmd_version"] = cmd_version
        if process:
            record["process_id"] = str(process.id)
        return record

    @staticmethod
    def from_json(record: dict[str, Any], overrides: dict[str, Any] | None = None):
        """
        Create/update ArchiveResult from JSON dict.

        Args:
            record: JSON dict with 'snapshot_id', 'plugin', etc.
            overrides: Optional dict of field overrides

        Returns:
            ArchiveResult instance or None
        """
        snapshot_id = record.get("snapshot_id")
        plugin = record.get("plugin")

        if not snapshot_id or not plugin:
            return None

        # Try to get existing by ID first
        result_id = record.get("id")
        if result_id:
            try:
                return ArchiveResult.objects.get(id=result_id)
            except ArchiveResult.DoesNotExist:
                pass

        # Get or create by the durable scheduler identity. Hooks in one plugin
        # share an output directory, while retries update only their exact row.
        try:
            snapshot = Snapshot.objects.get(id=snapshot_id)

            result, _ = ArchiveResult.get_or_create_by_hook(
                snapshot,
                plugin,
                record.get("hook_name", ""),
                defaults={
                    "status": record.get("status", "queued"),
                    "output_str": record.get("output_str", ""),
                },
            )
            return result
        except Snapshot.DoesNotExist:
            return None

    def save(self, *args, hook_subscribed: bool | None = None, **kwargs):
        is_new = self._state.adding
        update_fields = kwargs.get("update_fields")
        refresh_snapshot_size = (
            is_new
            or update_fields is None
            or "output_size" in update_fields
            or "snapshot" in update_fields
            or "snapshot_id" in update_fields
        )
        old_snapshot_id = None
        old_output_size = 0
        if refresh_snapshot_size and not is_new:
            old_values = type(self).objects.filter(pk=self.pk).values("snapshot_id", "output_size").first()
            if old_values:
                old_snapshot_id = old_values["snapshot_id"]
                old_output_size = int(old_values["output_size"] or 0)

        # ArchiveResult rows are updated on every plugin event. Resolving
        # DELETE_AFTER here is deceptively expensive because the effective
        # value lives on Snapshot/Crawl config, so a save of an already-loaded
        # result can still materialize parent objects and parse config. The
        # orchestrator owns the repair pass for these rows instead: it fills
        # missing delete_at values from fresh Snapshot/Crawl config when the
        # queue is idle, outside the hook-result write hot path.
        # Skip ModelWithOutputDir.save() to avoid creating index.json in plugin directories
        # Call the Django Model.save() directly instead
        from archivebox.api.webhook_events import check_hook_subscriptions

        with check_hook_subscriptions(self, update_fields, kwargs.get("using") or self._state.db, subscribed=hook_subscribed):
            models.Model.save(self, *args, **kwargs)
        if refresh_snapshot_size:
            current_snapshot_id = self.snapshot_id
            snapshot_ids = {snapshot_id for snapshot_id in (old_snapshot_id, current_snapshot_id) if snapshot_id}
            current_output_size = int(self.output_size or 0)
            if len(snapshot_ids) > 1:
                # Moving an ArchiveResult between Snapshots is rare and cannot
                # be represented as a single delta on one parent row. Keep the
                # conservative aggregate fallback for that shape.
                transaction.on_commit(lambda: type(self).refresh_snapshot_output_sizes(snapshot_ids))
            elif current_snapshot_id:
                # Hook-result projection updates ArchiveResult rows at very
                # high frequency during indexing. Re-aggregating every sibling
                # row for the parent Snapshot on each save turns those short
                # writes into a table-scan hot path. For the common case where
                # the result stays attached to the same Snapshot, the persisted
                # parent total is exactly the old total plus this row's size
                # delta; F() keeps that update atomic with concurrent result
                # saves for other plugins on the same Snapshot.
                size_delta = current_output_size if is_new else current_output_size - old_output_size
                if size_delta:
                    transaction.on_commit(
                        lambda: Snapshot.objects.filter(pk=current_snapshot_id).update(
                            output_size=F("output_size") + size_delta,
                            modified_at=timezone.now(),
                        ),
                    )

    def safe_update(self, update_fields: Mapping[str, Any], *, refresh: bool = True) -> bool:
        """Compare-and-swap one loaded ArchiveResult without opening a transaction."""
        expected_modified_at = self.modified_at
        previous_output_size = int(self.output_size or 0)
        values = dict(update_fields)
        values.setdefault("modified_at", timezone.now())
        updated = type(self).objects.filter(pk=self.pk, modified_at=expected_modified_at).update(**values)
        if updated == 1:
            for field, value in values.items():
                setattr(self, field, value)
            if "output_size" in values:
                size_delta = int(values["output_size"] or 0) - previous_output_size
                if size_delta:
                    Snapshot.objects.filter(pk=self.snapshot_id).update(
                        output_size=F("output_size") + size_delta,
                        modified_at=timezone.now(),
                    )
        if refresh:
            try:
                self.refresh_from_db()
            except type(self).DoesNotExist:
                pass
        return updated == 1

    def delete(self, using=None, keep_parents=False):
        from django.db import connections

        using = using or self._state.db or "default"
        if not self.plugin or connections[using].in_atomic_block:
            return super().delete(using=using, keep_parents=keep_parents)
        # A historical snapshot can have multiple directory spellings. Pin
        # the selected path before the collector starts its transaction.
        from archivebox.misc.db import sqlite_immediate_transaction_mode

        self._prepared_delete_paths = self.validate_output_paths_for_delete((self.output_dir,))
        try:
            # As for Snapshot.delete, the collector reads before its first
            # write. Reserve the SQLite writer before those reads so a
            # concurrent capture cannot invalidate the transaction snapshot.
            with sqlite_immediate_transaction_mode(using):
                return super().delete(using=using, keep_parents=keep_parents)
        finally:
            del self._prepared_delete_paths

    def schedule_delete_cleanup(self, *, using: str | None = None) -> None:
        """Remove shared plugin output and refresh persisted Snapshot metadata after commit."""
        from archivebox.storage.backends import valid_name

        snapshot_id = self.snapshot_id
        result_id = str(self.pk)
        plugin = self.plugin
        # A result owns one directory under its snapshot. Check this even
        # during cascades, without fetching the parent for every result.
        if plugin and ("/" in plugin or not valid_name(plugin)):
            raise ValueError(f"Invalid plugin directory: {plugin!r}")
        # Legacy results without a plugin own no directory, but their bytes
        # and index entries still belong to the snapshot until deletion.
        prepared = getattr(self, "_prepared_delete_paths", None)
        if prepared == ():
            return  # The enclosing crawl already scheduled the snapshot directory.

        def cleanup() -> None:
            # Legacy layout selection can stat remote mounts. Resolve the
            # surviving snapshot only after the deletion has committed.
            snapshot = Snapshot.objects.using(using).filter(pk=snapshot_id).first()
            if snapshot is None:
                return
            from archivebox.storage.cleanup import plugin_in_use

            if plugin and not plugin_in_use(snapshot, plugin, using):
                type(self).delete_output_paths(prepared or (snapshot.output_dir / plugin,))
            type(self).refresh_snapshot_output_sizes({snapshot_id})
            try:
                snapshot.refresh_from_db(fields=["output_size", "modified_at"])
                if "archive_remote" in settings.STORAGES:
                    from archivebox.storage.workers import prepare_rerun

                    prepare_rerun(snapshot)
                snapshot.write_index_jsonl(deleted_result_id=result_id)
            except Snapshot.DoesNotExist:
                return  # The snapshot deletion also owns the index.

        transaction.on_commit(cleanup, using=using)

    @staticmethod
    def recorded_output_sizes(results) -> tuple[dict[str, int], int]:
        """Return distinct snapshot-relative sizes and bytes without a saved path."""
        files: dict[str, int] = {}
        unattributed_bytes = 0
        # Later records are more likely to describe bytes from a retried hook.
        for result in sorted(results, key=lambda item: (item.modified_at, item.pk), reverse=True):
            # Current persisted manifests already contain their sizes and
            # path metadata. Normalize only older non-mapping encodings.
            file_map = result.output_files
            if not isinstance(file_map, dict) or not all(isinstance(value, dict) for value in file_map.values()):
                file_map = result.output_file_map()
            attributed = 0
            for key, metadata in file_map.items():
                path = ArchiveResult._resolve_output_file_path(result.plugin, key, file_map)
                if not path:
                    continue
                path = "/".join(part for part in path.split("/") if part not in ("", "."))
                if not path:
                    continue
                size = ArchiveResult._coerce_output_file_size(metadata.get("size"))
                files.setdefault(path, size)
                attributed += size
            # Old results sometimes have only the materialized byte count.
            unattributed_bytes += max((result.output_size or 0) - attributed, 0)
        return files, unattributed_bytes

    @staticmethod
    def refresh_snapshot_output_sizes(snapshot_ids, *, snapshot_dir=None):
        for snapshot_id in snapshot_ids:
            results = ArchiveResult.objects.filter(snapshot_id=snapshot_id).only(
                "id",
                "modified_at",
                "plugin",
                "output_files",
                "output_size",
            )
            if snapshot_dir is not None:
                from archivebox.storage.inventory import reconcile_result_files

                reconcile_result_files(results, root=snapshot_dir)
            else:
                results = results.filter(output_size__gt=0)
            files, unattributed_bytes = ArchiveResult.recorded_output_sizes(results)
            Snapshot.objects.filter(pk=snapshot_id).update(
                output_size=sum(files.values()) + unattributed_bytes,
                modified_at=timezone.now(),
            )

    @cached_property
    def snapshot_dir(self):
        return Path(self.snapshot.output_dir)

    @cached_property
    def url(self):
        return self.snapshot.url

    @property
    def api_url(self) -> str:
        return str(reverse_lazy("api-1:get_archiveresult", args=[self.id]))

    def get_absolute_url(self):
        from archivebox.core.routes_util import build_snapshot_detail_path

        return build_snapshot_detail_path(self.snapshot.archive_path_from_db, output_path=self.plugin)

    @property
    def is_paused(self) -> bool:
        return self.status == self.StatusChoices.PAUSED

    @staticmethod
    def _normalize_output_files(raw_output_files: Any) -> dict[str, dict[str, Any]]:
        from abx_dl.output_files import OutputManifest

        return OutputManifest.from_value(raw_output_files).as_mapping()

    @staticmethod
    def _coerce_output_file_size(value: Any) -> int:
        try:
            return max(int(value or 0), 0)
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _replay_file_map(output_files: Any) -> dict[str, dict[str, Any]]:
        # Hooks already validated canonical metadata. Only older path lists and
        # incomplete records need to construct a model for each captured asset.
        if isinstance(output_files, dict) and all(
            isinstance(metadata, dict)
            and isinstance(metadata.get("extension"), str)
            and isinstance(metadata.get("mimetype"), str)
            and type(metadata.get("size")) is int
            and "path" not in metadata
            for metadata in output_files.values()
        ):
            return output_files
        return ArchiveResult._normalize_output_files(output_files)

    def output_file_map(self) -> dict[str, dict[str, Any]]:
        # Views opt into this cache on their read-only, request-local rows.
        # Runner-owned results must still reflect metadata changed during a hook.
        if "_render_output_file_map" in self.__dict__:
            return self._render_output_file_map
        if "_replay_primary_files" in self.__dict__:
            # A path-only lookup can defer decoding until metadata is requested.
            # Reuse the same DB value, even if the result was rewritten since.
            self._render_output_file_map = self._replay_file_map(json.loads(self._replay_primary_files))
            return self._render_output_file_map
        return self._normalize_output_files(self.output_files)

    def output_file_paths(self) -> list[str]:
        return list(self.output_file_map().keys())

    def output_file_path(
        self,
        path: str,
        output_file_map: dict[str, dict[str, Any]] | None = None,
    ) -> str | None:
        """Resolve an output_files key to its snapshot-relative path."""
        output_file_map = output_file_map if output_file_map is not None else self.output_file_map()
        return self._resolve_output_file_path(self.plugin, path, output_file_map)

    @staticmethod
    def _resolve_output_file_path(plugin: str, path: str, output_file_map: dict[str, dict[str, Any]]) -> str | None:
        requested_path = str(path or "")
        # Manifest keys are relative POSIX paths; checking their components
        # needs no pathlib allocation for every icon and replay lookup.
        if not requested_path or requested_path.startswith("/") or ".." in requested_path.split("/"):
            return None

        prefix = f"{plugin}/"
        alternate = requested_path.removeprefix(prefix) if requested_path.startswith(prefix) else prefix + requested_path
        for candidate in (requested_path, alternate):
            file_info = output_file_map.get(candidate)
            if not isinstance(file_info, dict):
                continue
            if file_info.get("root_relative"):
                return candidate.removeprefix(prefix)
            return candidate if candidate.startswith(prefix) else prefix + candidate
        return None

    def update_output_metadata_from_filesystem(self, snapshot_dir: Path | None = None, save: bool = True, full_scan: bool = False) -> bool:
        from abx_dl.output_files import OutputManifest, output_file_from_path

        # Running and cancelled attempts have no new capture outcome to hydrate.
        # Shared plugin directories may contain another hook's or an earlier
        # attempt's files; only a new result event may replace this row's output.
        if self.status in {self.StatusChoices.QUEUED, self.StatusChoices.STARTED, self.StatusChoices.SKIPPED}:
            return False

        snapshot_dir = Path(snapshot_dir or self.snapshot.output_dir)
        exclude_names = {"stdout.log", "stderr.log", "process.pid", "hook.pid", "listener.pid"}
        output_files: dict[str, dict[str, Any]] = {}

        def add_file(file_path: Path, rel_path: str, *, root_relative: bool = False) -> None:
            try:
                if not file_path.is_file() or file_path.name in exclude_names:
                    return
            except OSError:
                return
            metadata = output_file_from_path(file_path, relative_to=file_path.parent).model_dump(exclude={"path"})
            if root_relative:
                metadata["root_relative"] = True
            output_files[rel_path] = metadata

        from archivebox.plugins.discovery import plugin_output_is_text

        output_lines = () if plugin_output_is_text(self.plugin) else str(self.output_str or "").splitlines()
        for raw_line in output_lines:
            raw_output = raw_line.strip().lstrip("/")
            if not raw_output or raw_output in {".", "./", "/"} or "://" in raw_output or raw_output.startswith("/"):
                continue
            if not self._looks_like_output_path(raw_output, self.plugin):
                continue

            raw_path = Path(raw_output)
            if raw_output.startswith(f"{self.plugin}/"):
                plugin_relative = raw_output.removeprefix(f"{self.plugin}/")
                add_file(snapshot_dir / raw_output, plugin_relative)
            elif len(raw_path.parts) == 1:
                add_file(snapshot_dir / self.plugin / raw_output, raw_output)
                add_file(snapshot_dir / raw_output, raw_output, root_relative=True)
            else:
                add_file(snapshot_dir / self.plugin / raw_output, raw_output)
                add_file(snapshot_dir / raw_output, raw_output, root_relative=True)

        plugin_dir = snapshot_dir / self.plugin
        if (full_scan or not output_files) and plugin_dir.is_dir():
            from archivebox.core.collection_dedupe import permitted_shared_file
            from abx_dl.services.process_service import ProcessService

            options: dict[str, Any] = {}
            if hasattr(ProcessService, "shared_file"):
                options["shared_file"] = lambda path: permitted_shared_file(snapshot_dir, path, path.resolve())
            output_files = OutputManifest.scan(plugin_dir, containment_root=snapshot_dir, **options).as_mapping()

        if not output_files:
            return False

        manifest = OutputManifest.from_value(output_files)
        total_size = manifest.total_size
        output_mimetypes = ",".join(manifest.mimetypes)
        if self.output_files == output_files and self.output_size == total_size and self.output_mimetypes == output_mimetypes:
            return False

        self.output_files = output_files
        self.output_size = total_size
        self.output_mimetypes = output_mimetypes
        self.modified_at = timezone.now()
        if save:
            self.save(update_fields=["output_files", "output_size", "output_mimetypes", "modified_at"])
        return True

    @staticmethod
    def _looks_like_output_path(raw_output: str | None, plugin_name: str | None = None) -> bool:
        value = str(raw_output or "").strip()
        if value in ("", ".", "./", "/"):
            return False
        if plugin_name and value.startswith(f"{plugin_name}/"):
            return True
        path = Path(value)
        if path.is_absolute():
            return True
        if path.suffix:
            return True
        if "/" in value and "\\" not in value and " " not in value:
            left, _, right = value.partition("/")
            if left and right and all(ch.isalnum() or ch in "+-." for ch in left + right):
                return False
        return False

    @staticmethod
    def _fallback_output_file_path(
        output_file_paths: Sequence[str],
        plugin_name: str | None = None,
        output_file_map: dict[str, dict[str, Any]] | None = None,
    ) -> str | None:
        from archivebox.plugins.discovery import get_screenshot_filenames

        # A lower page can be larger than the cover. Apply the same order
        # during filesystem repair, export and DB-only list rendering.
        screenshot_filenames = get_screenshot_filenames(plugin_name or "")
        for filename in screenshot_filenames:
            for path in (filename, f"{plugin_name}/{filename}"):
                if path in output_file_paths:
                    return path

        preferred_names = (
            "index.html",
            "index.htm",
            "output.html",
            "content.html",
            "article.html",
            "snapshot.mhtml",
            "snapshot.mht",
            "output.pdf",
            "index.pdf",
            "content.txt",
            "output.txt",
            "index.txt",
            "index.md",
            "index.json",
            "article.json",
        )

        names = {}
        candidates = []
        html_previews = []
        # Test suffixes in C instead of parsing and indexing every asset's
        # basename/extension. Most captures select HTML and never inspect the
        # image/media groups or their metadata.
        for path in output_file_paths:
            normalized = path.rstrip("/").lower()
            # Older manifests can contain only an HTML preview. Prefer real
            # images when present and never return a metadata sidecar.
            if screenshot_filenames and not normalized.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico")):
                if normalized.endswith((".html", ".htm")):
                    html_previews.append(path)
                continue
            if normalized.endswith((".pid", ".log", ".sh")):
                continue
            candidates.append((path, normalized))
            if normalized.endswith(preferred_names):
                name = normalized.rpartition("/")[2]
                if name == "index.html":
                    return path
                names.setdefault(name, path)
        if not candidates:
            return ArchiveResult._fallback_output_file_path(html_previews, output_file_map=output_file_map) if html_previews else None
        for name in preferred_names:
            if name in names:
                return names[name]
        from archivebox.plugins.discovery import get_plugin_output_extension_preference

        ext_groups = get_plugin_output_extension_preference(plugin_name or "") or (
            (".html", ".htm", ".mhtml", ".mht", ".pdf"),
            (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico"),
            (".json", ".jsonld", ".jsonl", ".txt", ".md", ".csv", ".tsv"),
            (".mp4", ".webm", ".mp3", ".opus", ".ogg", ".wav"),
        )
        output_file_map = output_file_map or {}
        for group in ext_groups:
            # A plugin may explicitly prefer a compound suffix such as
            # .mp4.part. Matching .mp4 alone still requires a finished file.
            group_candidates = [
                path for path, normalized in candidates if normalized.endswith(group) and normalized.rpartition("/")[2] not in group
            ]
            if group_candidates:
                return max(
                    group_candidates,
                    key=lambda path: ArchiveResult._coerce_output_file_size(output_file_map.get(path, {}).get("size")),
                )
        return None

    @staticmethod
    def _scan_output_file_map(dir_path: Path, *, max_scan: int | None = None) -> dict[str, dict[str, Any]]:
        """Collect read-only metadata for the existing output preview selector."""
        file_map: dict[str, dict[str, Any]] = {}

        scanned = 0
        pending = [dir_path]
        while pending:
            parent = pending.pop()
            directories = []
            try:
                # WHY: os.walk discards DirEntry metadata, causing another
                # lstat + stat per file on remote/FUSE archives. Reuse it here.
                with os.scandir(parent) as entries:
                    for entry in entries:
                        # WHY: an unlimited discovery never needs the target
                        # type of excluded aliases/hidden entries. Keep limited
                        # scans' historical file-count cutoff unchanged.
                        if max_scan is None and (entry.name.startswith(".") or entry.is_symlink()):
                            continue
                        try:
                            is_directory = entry.is_dir()
                        except OSError:
                            # Match os.walk: inaccessible symlink targets are
                            # files here, then excluded below without reading.
                            is_directory = False
                        if is_directory:
                            if not entry.name.startswith(".") and not entry.is_symlink():
                                directories.append(Path(entry.path))
                            continue
                        scanned += 1
                        if max_scan is not None and scanned > max_scan:
                            return file_map
                        if entry.is_symlink() or entry.name.startswith("."):
                            continue
                        try:
                            size = entry.stat().st_size
                        except FileNotFoundError:
                            # Cleanup can unlink a file after enumeration.
                            continue
                        file_map[os.path.relpath(entry.path, dir_path)] = {"size": size}
            except FileNotFoundError:
                # Captures can remove an already queued directory; a queued
                # snapshot may not have an output root at all.
                continue
            pending.extend(reversed(directories))
        return file_map

    def embed_path_db(self, output_file_map: dict[str, dict[str, Any]] | None = None) -> str | None:
        # Replay resolves this on its read-only row for both hook ownership
        # and Memento headers. An explicit map always takes precedence.
        if output_file_map is None and "_render_embed_path" in self.__dict__:
            return self._render_embed_path
        output_file_map = output_file_map if output_file_map is not None else self.output_file_map()

        output_str = "" if "output_str" in self.get_deferred_fields() else self.output_str
        return self.resolve_embed_path(self.plugin, output_str, output_file_map)

    @classmethod
    def resolve_embed_path(
        cls,
        plugin: str,
        output_str: str | None,
        output_file_map: dict[str, dict[str, Any]],
    ) -> str | None:
        """Pick the output file that represents a result, from DB fields only.

        A classmethod so list pages can resolve plain value rows without
        instantiating a model per result (see archivebox.core.list_results_util).
        """
        from archivebox.plugins.discovery import get_screenshot_filenames, plugin_output_is_text

        if output_str and not plugin_output_is_text(plugin):
            raw_output = str(output_str).strip()
            if cls._looks_like_output_path(raw_output, plugin):
                output_path = Path(raw_output)
                if output_path.is_absolute():
                    return None

                candidates: list[str] = []
                if raw_output.startswith(f"{plugin}/"):
                    candidates.append(raw_output)
                elif len(output_path.parts) == 1:
                    candidates.append(f"{plugin}/{raw_output}")
                    candidates.append(raw_output)
                else:
                    candidates.append(raw_output)

                if not output_file_map:
                    # Legacy rows still have a stored display path. Do not probe
                    # payload storage while rendering a live snapshot page.
                    return candidates[0] if ".." not in output_path.parts else None

                # Only reorder the standard tiles and viewport. An explicit
                # custom output remains the primary file even if a default
                # screenshot is also present in the same manifest.
                candidates[:0] = get_screenshot_filenames(plugin, output_path.name)
                for relative_path in candidates:
                    resolved_path = cls._resolve_output_file_path(plugin, relative_path, output_file_map)
                    if resolved_path:
                        return resolved_path

        # OutputManifest orders paths lexically; JSONB key order does not.
        # Keep fallback names and equal-size ties identical on both databases.
        output_file_paths = sorted(output_file_map)
        if output_file_paths:
            fallback_path = cls._fallback_output_file_path(output_file_paths, plugin, output_file_map)
            if fallback_path:
                return cls._resolve_output_file_path(plugin, fallback_path, output_file_map)

        return None

    def embed_path(self) -> str | None:
        """
        Get the relative path to the embeddable output file for this result.

        This is intentionally DB-backed only so snapshot/admin rendering stays
        fast and predictable without filesystem probes.
        """
        return self.embed_path_db()

    def output_folder_path(self) -> str:
        """Return the physical folder for this result's files, using saved metadata."""
        output_path = self.embed_path_db()
        if output_path and not output_path.startswith(f"{self.plugin}/"):
            parent = Path(output_path).parent.as_posix()
            return "" if parent == "." else parent
        return self.plugin

    @property
    def output_dir_name(self) -> str:
        return self.plugin

    @property
    def output_dir_parent(self) -> str:
        return str(Path(self.snapshot.output_dir).relative_to(CONSTANTS.DATA_DIR))

    # Properties that delegate to Process model (for backwards compatibility)
    # These properties will replace the direct fields after migration is complete
    # They allow existing code to continue using archiveresult.pwd, .cmd, etc.

    # Note: After migration 3 creates Process records and migration 5 removes the old fields,
    # these properties provide seamless access to Process data through ArchiveResult

    # Uncommented after migration 3 completed - properties now active
    @property
    def process_record(self):
        if not self.process_id:
            return None
        try:
            return self.process
        except ObjectDoesNotExist:
            return None

    @property
    def pwd(self) -> str:
        """Working directory metadata without probing archive storage."""
        process = self.process_record
        return (
            process.pwd
            if process and process.pwd
            else str(self.snapshot.get_storage_path_for_version(self.snapshot.fs_version) / self.plugin)
        )

    @property
    def cmd(self) -> list:
        """Command array (from Process)."""
        process = self.process_record
        cmd = process.cmd if process else []
        # Already-imported legacy descriptions must satisfy the same array
        # contract without rewriting historical rows during an API read.
        return [cmd] if isinstance(cmd, str) and cmd else cmd or []

    @property
    def cmd_version(self) -> str:
        """Command version (from Process.binary)."""
        process = self.process_record
        return process.cmd_version if process else ""

    @property
    def binary(self):
        """Binary FK (from Process)."""
        process = self.process_record
        return process.binary if process else None

    @property
    def iface(self):
        """Network interface FK (from Process)."""
        process = self.process_record
        return process.iface if process else None

    @property
    def machine(self):
        """Machine FK (from Process)."""
        process = self.process_record
        return process.machine if process else None

    @property
    def timeout(self) -> int:
        """Timeout in seconds (from Process)."""
        process = self.process_record
        return process.timeout if process else 120

    def _url_passes_filters(self, url: str) -> bool:
        """Check if URL passes URL_ALLOWLIST and URL_DENYLIST config filters.

        Uses the centralized config resolver so frozen crawl/snapshot values
        and live Machine/Persona execution values apply in their scoped order.
        """
        return self.snapshot.crawl.url_passes_filters(url, snapshot=self.snapshot)

    @property
    def output_dir(self) -> Path:
        """Get the output directory for this plugin's results."""
        return Path(self.snapshot.output_dir) / self.plugin
