import uuid

from django.conf import settings
from django.db import models

from apps.common.encryption import EncryptedJSONField
from apps.common.managers import WorkspaceScopedModel


class Shop(WorkspaceScopedModel):
    """A sales channel the workspace sells through.

    One row per (platform, shop). The adapter that talks to the platform is
    picked by ``channel``; credentials live in an encrypted JSON blob so an API
    key never sits in plaintext next to the row.
    """

    class Platform(models.TextChoices):
        TIKTOK_SHOP = "tiktok_shop", "TikTok Shop"
        AMAZON = "amazon", "Amazon"
        SHOPEE = "shopee", "Shopee"
        LAZADA = "lazada", "Lazada"
        TEMU = "temu", "Temu"
        OTHER = "other", "Other"

    class Channel(models.TextChoices):
        MANUAL = "manual", "Manual"
        CSV = "csv", "CSV import"
        EMAIL = "email", "Email (IMAP)"
        API = "api", "Platform API"
        WEBHOOK = "webhook", "Platform webhook"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    platform = models.CharField(max_length=24, choices=Platform.choices)
    channel = models.CharField(max_length=12, choices=Channel.choices, default=Channel.MANUAL)
    name = models.CharField(max_length=100)
    #: Provider-side shop id (TikTok shop_id, Amazon seller id, ...).
    external_id = models.CharField(max_length=128, blank=True, default="", db_index=True)
    #: Never rendered: tokens, refresh tokens, IMAP password, webhook secret.
    credentials = EncryptedJSONField(blank=True, null=True)
    is_active = models.BooleanField(default=True)
    sync_enabled = models.BooleanField(default=False)
    last_sync_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("platform", "name")
        constraints = [
            models.UniqueConstraint(
                fields=("workspace", "platform", "name"), name="commerce_shop_unique_per_workspace"
            )
        ]
        indexes = [models.Index(fields=["workspace", "is_active"], name="commerce_shop_active_idx")]

    def __str__(self) -> str:
        return f"{self.get_platform_display()} · {self.name}"

    def credential(self, key: str, default=None):
        """Read one credential without handing the whole blob to a template."""
        return (self.credentials or {}).get(key, default)


class SupportConversation(WorkspaceScopedModel):
    """A buyer conversation on a shop channel.

    ``body`` / ``reply_draft`` keep the original single-message shape so the
    triage screen and its revision lock keep working; the thread itself lives in
    :class:`ConversationMessage`. Manual entry is now one channel among several
    rather than the only way a row can exist.
    """

    class Platform(models.TextChoices):
        TIKTOK_SHOP = "tiktok_shop", "TikTok Shop"
        AMAZON = "amazon", "Amazon"
        SHOPEE = "shopee", "Shopee"
        LAZADA = "lazada", "Lazada"
        TEMU = "temu", "Temu"
        OTHER = "other", "Other"

    class Status(models.TextChoices):
        OPEN = "open", "Open"
        PENDING = "pending", "Pending buyer"
        RESOLVED = "resolved", "Resolved"
        ARCHIVED = "archived", "Archived"

    class Channel(models.TextChoices):
        MANUAL = "manual", "Manual"
        CSV = "csv", "CSV import"
        EMAIL = "email", "Email (IMAP)"
        API = "api", "Platform API"
        WEBHOOK = "webhook", "Platform webhook"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    shop = models.ForeignKey(
        Shop, null=True, blank=True, on_delete=models.SET_NULL, related_name="conversations"
    )
    platform = models.CharField(max_length=24, choices=Platform.choices)
    channel = models.CharField(max_length=12, choices=Channel.choices, default=Channel.MANUAL)
    shop_name = models.CharField(max_length=100)
    subject = models.CharField(max_length=140)
    buyer_alias = models.CharField(max_length=100, blank=True)
    order_reference = models.CharField(max_length=100, blank=True)
    body = models.TextField(max_length=6000)
    reply_draft = models.TextField(max_length=6000, blank=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.OPEN)
    revision = models.PositiveBigIntegerField(default=1, editable=False)
    #: Provider-side conversation id; with ``shop`` it makes ingest idempotent.
    external_id = models.CharField(max_length=191, blank=True, default="", db_index=True)
    assignee = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="commerce_conversations",
    )
    unread_count = models.PositiveIntegerField(default=0)
    last_message_at = models.DateTimeField(null=True, blank=True)
    first_response_at = models.DateTimeField(null=True, blank=True)
    tags = models.JSONField(default=list, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="commerce_conversations_created",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-created_at", "-id")
        indexes = [
            models.Index(fields=["workspace", "status", "-created_at"], name="commerce_inbox_status_idx"),
            models.Index(fields=["shop", "external_id"], name="commerce_conversation_ext_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=("shop", "external_id"),
                condition=models.Q(external_id__gt=""),
                name="commerce_conversation_unique_external",
            )
        ]


class ConversationMessage(models.Model):
    """One message inside a conversation thread."""

    class Direction(models.TextChoices):
        INBOUND = "inbound", "Inbound"
        OUTBOUND = "outbound", "Outbound"
        NOTE = "note", "Internal note"

    class Delivery(models.TextChoices):
        RECEIVED = "received", "Received"
        QUEUED = "queued", "Queued"
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    conversation = models.ForeignKey(
        SupportConversation, on_delete=models.CASCADE, related_name="messages"
    )
    direction = models.CharField(max_length=10, choices=Direction.choices)
    body = models.TextField(max_length=6000)
    author_label = models.CharField(max_length=100, blank=True, default="")
    external_id = models.CharField(max_length=191, blank=True, default="", db_index=True)
    delivery_status = models.CharField(
        max_length=10, choices=Delivery.choices, default=Delivery.RECEIVED
    )
    attachments = models.JSONField(default=list, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("created_at", "id")
        indexes = [models.Index(fields=["conversation", "created_at"], name="commerce_message_thread_idx")]


class OrderSnapshot(models.Model):
    """A point-in-time copy of a marketplace order, optionally tied to a chat.

    Order data is what the auto-intake rules read (unshipped and overdue,
    after-sales, stalled tracking), so it lives apart from the conversation text
    and keeps the raw provider payload for replay.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(
        "workspaces.Workspace", on_delete=models.CASCADE, related_name="commerce_orders"
    )
    shop = models.ForeignKey(Shop, null=True, blank=True, on_delete=models.SET_NULL, related_name="orders")
    conversation = models.ForeignKey(
        SupportConversation, null=True, blank=True, on_delete=models.SET_NULL, related_name="orders"
    )
    order_reference = models.CharField(max_length=100, db_index=True)
    status = models.CharField(max_length=40, blank=True, default="")
    amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    currency = models.CharField(max_length=8, blank=True, default="")
    buyer_label = models.CharField(max_length=100, blank=True, default="")
    raw = models.JSONField(default=dict, blank=True)
    fetched_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-created_at",)
        constraints = [
            models.UniqueConstraint(fields=("shop", "order_reference"), name="commerce_order_unique_per_shop")
        ]
        indexes = [models.Index(fields=["workspace", "status"], name="commerce_order_status_idx")]


class SyncRun(models.Model):
    """Audit row for one ingestion attempt, whatever the channel."""

    class Status(models.TextChoices):
        RUNNING = "running", "Running"
        OK = "ok", "OK"
        PARTIAL = "partial", "Partial"
        FAILED = "failed", "Failed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(
        "workspaces.Workspace", on_delete=models.CASCADE, related_name="commerce_sync_runs"
    )
    shop = models.ForeignKey(Shop, null=True, blank=True, on_delete=models.SET_NULL, related_name="sync_runs")
    source = models.CharField(max_length=24)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.RUNNING)
    fetched = models.PositiveIntegerField(default=0)
    created = models.PositiveIntegerField(default=0)
    updated = models.PositiveIntegerField(default=0)
    error = models.TextField(blank=True, default="")
    started_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-started_at",)
