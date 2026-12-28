"""TikTok inbox handoffs are not PlatformPosts and never affect published counts."""

import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone

from apps.common.encryption import EncryptedTextField


class OriginalUpload(models.Model):
    """Bytes selected in the composer, before asynchronous video metadata exists."""

    asset = models.OneToOneField(
        "media_library.MediaAsset", primary_key=True, on_delete=models.CASCADE, related_name="+"
    )
    digest = models.CharField(max_length=64)


class UploadFence(models.Model):
    """One ordering point per tenant, application and bearer; never a grant."""

    credential = models.CharField(primary_key=True, max_length=64)
    revision = models.UUIDField(default=uuid.uuid4)
    observed_at = models.DateTimeField(default=timezone.now)
    # Durable interlock, not proof of consent. No additional token material.
    revocation = models.CharField(max_length=12, blank=True, default="", db_default="")


class UploadGrant(models.Model):
    # A failed local disconnect may be resumed, not sent to the platform twice.
    # This keyed digest belongs to the departing account only; it is not consent.
    disconnect_key = models.CharField(max_length=64, blank=True, default="", db_default="")
    credential = models.CharField(max_length=64, blank=True, db_index=True)
    account = models.OneToOneField("social_accounts.SocialAccount", primary_key=True, on_delete=models.CASCADE)
    generation = models.UUIDField(default=uuid.uuid4)
    receipt = models.CharField(max_length=64, blank=True)
    expires_at = models.DateTimeField(null=True)


class Transfer(models.Model):
    class State(models.TextChoices):
        QUEUED = "queued", "Queued"
        INITIALIZING = "initializing", "Initializing"
        UPLOADING = "uploading", "Uploading"
        PROCESSING = "processing", "Processing"
        INBOX = "inbox", "Delivered to TikTok inbox"
        COMPLETED = "completed", "Finished by creator"
        BLOCKED = "blocked", "Not transferred"
        FAILED = "failed", "Failed"
        LIMITED = "limited", "Limit reached"
        AUTHORIZATION = "authorization", "Upload permission unavailable"
        UNKNOWN = "unknown", "Unconfirmed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE)
    organization_id = models.UUIDField()
    # Keep the non-secret deduplication barrier even after account/media removal.
    account_id = models.UUIDField()
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    asset_id = models.UUIDField()
    post_id = models.UUIDField(null=True)
    channel = models.CharField(max_length=64)
    generation = models.UUIDField()
    version = models.CharField(max_length=64)
    content_hash = models.CharField(max_length=64)
    nonce = models.UUIDField(unique=True)
    hold_key = models.CharField(max_length=64, null=True, unique=True)
    publish_id = EncryptedTextField(blank=True, default="")
    state = models.CharField(max_length=20, choices=State.choices, default=State.QUEUED)
    reason = models.CharField(max_length=24, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    next_at = models.DateTimeField(default=timezone.now, null=True, db_index=True)
    started_at = models.DateTimeField(null=True)
    put_at = models.DateTimeField(null=True)
    delivered_at = models.DateTimeField(null=True)
    inspected_at = models.DateTimeField(null=True)
    polls = models.PositiveIntegerField(default=0)
    revision = models.PositiveIntegerField(default=0)
