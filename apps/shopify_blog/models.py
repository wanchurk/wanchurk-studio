import uuid

from django.conf import settings
from django.db import models


class SandboxBlogTarget(models.Model):
    """A trusted fixture grants this workspace exactly one synthetic shop/blog pair.

    The web surface may bind an existing row, never provision a new destination.
    The shop key is a fixture label, not a domain, access token or installation.
    """

    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE)
    shop = models.SlugField()
    blog_id = models.PositiveBigIntegerField()
    # Asserted by the local fixture, never by a browser or an actual storefront.
    protected_fixture = models.BooleanField(default=False)
    bound = models.BooleanField(default=False)
    # Provisioned with the synthetic shop, never selected by the editor. No implicit UTC fallback.
    merchant_timezone = models.CharField(max_length=64, blank=True, default="")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["workspace", "shop", "blog_id"], name="sb_unique_sandbox_target")
        ]


class SandboxDraft(models.Model):
    """Local-only record, intentionally unrelated to the publisher and its queues."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    target = models.ForeignKey(SandboxBlogTarget, on_delete=models.CASCADE)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    article_input = models.JSONField()
    # At most one local draft effect, even if its simulated acknowledgement was lost.
    origin_request = models.OneToOneField(
        "SandboxDraftRequest", null=True, blank=True, related_name="+", on_delete=models.PROTECT
    )
    # Studio editor data is separate from the frozen hidden-article transport input.
    seo_title = models.CharField(max_length=255, blank=True, default="")
    seo_description = models.CharField(max_length=1024, blank=True, default="")
    # Soft reference: never takes ownership of a media-library file. Revalidate workspace and bytes on use.
    cover_asset_id = models.UUIDField(null=True, blank=True)
    cover_sha256 = models.CharField(max_length=64, blank=True, default="")


class SandboxSchedule(models.Model):
    """A local calendar intention, not a publisher job. No due-time consumer exists."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    draft = models.OneToOneField(SandboxDraft, on_delete=models.CASCADE, related_name="local_plan")
    due_utc = models.DateTimeField()
    timezone_name = models.CharField(max_length=64)


class SandboxMerchant(models.Model):
    """Trusted fixture enrollment, not an installation. principal is a local synthetic Studio user."""

    class Outcome(models.TextChoices):
        ACK = "ack"
        LOST_ACK = "lost_ack"
        NO_RECEIPT = "no_receipt"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE)
    shop = models.SlugField()
    # Pin the tenant of enrollment. Moving a workspace does not carry its merchant consent to another organization.
    organization = models.ForeignKey("organizations.Organization", on_delete=models.PROTECT)
    principal = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    generation = models.PositiveBigIntegerField(default=0)
    active = models.BooleanField(default=False)
    fixture_outcome = models.CharField(max_length=16, choices=Outcome.choices, default=Outcome.ACK)

    @property
    def revision(self):
        # Public compare-and-swap version, never proof of identity or a bearer credential.
        return f"{self.pk}:{self.generation}"

    class Meta:
        constraints = [models.UniqueConstraint(fields=["workspace", "shop"], name="sb_merchant_workspace_shop")]


class SandboxDraftRequest(models.Model):
    """No confirmed draft means unknown, not eligible for another execution."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    merchant = models.ForeignKey(SandboxMerchant, on_delete=models.PROTECT)
    generation = models.PositiveBigIntegerField()
    client_key = models.UUIDField()
    target = models.ForeignKey(SandboxBlogTarget, on_delete=models.PROTECT)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    payload_sha256 = models.CharField(max_length=64)
    attempted = models.BooleanField(default=False)
    confirmed_draft_id = models.UUIDField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["merchant", "generation", "client_key"], name="sb_request_per_grant")
        ]
