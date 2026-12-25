__package__ = "archivebox.api"

import secrets
from typing import TYPE_CHECKING
from uuid import NAMESPACE_URL, uuid5, UUID
from archivebox.uuid_compat import CompactUUIDField, uuid7

from django.conf import settings
from django.db import models
from django.utils import timezone
from signal_webhooks.models import WebhookBase

from archivebox.base_models.models import ModelWithHealthStats, get_or_create_system_user_pk

if TYPE_CHECKING:
    from django_stubs_ext.db.models import TypedModelMeta
else:
    # Match django-stubs' runtime base without importing its typing support.
    TypedModelMeta = object


def generate_secret_token() -> str:
    return secrets.token_hex(16)


class APIToken(models.Model):
    emoji: str = "🔑"
    id = CompactUUIDField(primary_key=True, default=uuid7, editable=False, unique=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, default=get_or_create_system_user_pk, null=False)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    modified_at = models.DateTimeField(auto_now=True)
    token = models.CharField(max_length=32, default=generate_secret_token, unique=True)
    expires = models.DateTimeField(null=True, blank=True)
    # Keep an empty allowlist distinct from a legacy administrator key.
    restricted = models.BooleanField(default=False)
    permissions = models.ManyToManyField(
        "auth.Permission",
        blank=True,
        related_name="+",
        limit_choices_to={"content_type__app_label": "core", "content_type__model": "snapshot"},
    )

    class Meta(TypedModelMeta):
        app_label = "api"
        verbose_name = "API Key"
        verbose_name_plural = "API Keys"

    def __str__(self) -> str:
        return self.token

    @property
    def token_redacted(self):
        return f"************{self.token[-4:]}"

    def is_valid(self, for_date=None):
        return not self.expires or self.expires >= (for_date or timezone.now())


# The original names in api.0008–0010 determine the UUIDs. Neither the
# current name nor the creator can distinguish renamed defaults from copies.
DEFAULT_RULE_IDS = frozenset(
    uuid5(NAMESPACE_URL, f"https://archivebox.io/admin/rules/{name}")
    for name in (
        "🛑 Stalled-snapshot-cleanup",
        "↻ Auto-retry-failed-snapshots",
        "🏷️ Set-depth-via-tags",
        "🏷️ Tag-blocked-snapshots",
        "🚫 Exclude-Amazon-ads",
        "🚫 Exclude-Amazon-recommendations",
        "🚫 Exclude-GitHub-Actions-job-logs",
        "🚫 Exclude-GitHub-comparisons",
        "🚫 Exclude-citation-redirects",
        "🚫 Exclude-Google-Scholar-lookups",
    )
)


if TYPE_CHECKING:
    # Django removes Meta from concrete models at runtime. The stubs retain
    # both abstract bases, so the override must be compatible with both.
    class _RuleMeta(WebhookBase.Meta, ModelWithHealthStats.Meta): ...
else:
    _RuleMeta = WebhookBase.Meta


class Rule(WebhookBase, ModelWithHealthStats):
    emoji: str = "🪝"
    id = CompactUUIDField(primary_key=True, default=uuid7, editable=False, unique=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, default=get_or_create_system_user_pk, null=False)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    modified_at = models.DateTimeField(auto_now=True)
    # Retain endpoint/token fields for existing HTTP subscriptions. New sequences
    # use actions; credentials remain in WebhookBase's encrypted TokenField.
    from archivebox.api.webhook_events import signal_choices

    # WebhookBase annotates the values read from instances. Django replaces the
    # inherited descriptors here to customize validation and event choices.
    if not TYPE_CHECKING:
        endpoint = models.URLField(max_length=2047, blank=True)
        last_success = models.DateTimeField(null=True, blank=True, default=None)
        last_failure = models.DateTimeField(null=True, blank=True, default=None)
        signal = models.CharField(max_length=255, choices=signal_choices)
    actions = models.JSONField(default=list, blank=True)
    folder_id: UUID | None
    folder = models.ForeignKey("core.Folder", null=True, blank=True, on_delete=models.CASCADE)
    any_folder = models.BooleanField(default=False)
    relationship = models.CharField(max_length=255, blank=True, default="")
    position = models.PositiveIntegerField(default=0)
    stop_processing = models.BooleanField(default=False)
    stop_on_failure = models.BooleanField(default=True)

    class Meta(_RuleMeta):
        app_label = "api"
        db_table = "api_outboundwebhook"
        verbose_name = "Rule"
        verbose_name_plural = "Rules"
        ordering = ("position", "created_at", "pk")
        constraints = []

    @property
    def plugin(self) -> str | None:
        """The installed plugin that supplied this rule, even after a rename."""
        from archivebox.plugins.discovery import get_rule_plugins

        return get_rule_plugins().get(self.pk)

    @property
    def is_default(self) -> bool:
        return self.pk in DEFAULT_RULE_IDS or self.plugin is not None

    @property
    def query(self):
        if self.actions and self.actions[0]["type"] == "search":
            return self.actions[0]["query"]
        return ""

    def clean(self):
        super().clean()
        from django.core.exceptions import ValidationError
        from signal_webhooks.typing import SignalChoices
        from archivebox.api.webhook_events import RELATIONSHIP_EVENTS, TAG_EVENTS, event_catalog
        from archivebox.api.webhook_actions import validate_actions

        supported = next((model for model in event_catalog() if model["ref"] == self.ref), None)
        if supported is None:
            raise ValidationError({"ref": "Choose an available object type."})
        if self.signal not in {event["key"] for event in supported["events"]} and self.signal not in SignalChoices.values:
            raise ValidationError({"signal": "Choose an event for this object type."})
        membership = self.signal in {"FOLDER_ENTERED", "FOLDER_LEFT"}
        if membership != bool(self.folder_id or self.any_folder) or (self.folder_id and self.any_folder):
            raise ValidationError({"folder": "Choose one folder or Any folder for a folder membership event only."})
        if self.signal in TAG_EVENTS:
            from archivebox.core.models import Tag

            scope = self.relationship
            if scope != "*" and not (scope.isascii() and scope.isdecimal() and Tag.objects.filter(pk=scope).exists()):
                raise ValidationError("Choose an existing tag or Any tag.")
        elif self.relationship and (
            self.signal not in RELATIONSHIP_EVENTS or self.relationship not in {item["id"] for item in supported["relationships"]}
        ):
            raise ValidationError({"relationship": "Choose a relationship for this object type and event."})
        if membership and self.ref != "archivebox.core.models.Snapshot":
            raise ValidationError({"signal": "Folder membership events apply to snapshots."})
        if self.actions:
            validate_actions(self)
        elif not self.endpoint:
            raise ValidationError({"actions": "Choose at least one action."})
        if self.signal == "PERIODIC" and not self.query:
            raise ValidationError({"actions": "Enter a snapshot search."})

    def __str__(self) -> str:
        return self.name
