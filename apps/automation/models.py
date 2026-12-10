"""Automation state for buyer conversations.

The product rule this encodes: a first inbound message may be answered
automatically *and* the team is told about it; the moment the buyer writes
again the conversation belongs to a human, and automation must not speak
again on that thread.

Nothing here sends anything by itself — :mod:`apps.automation.engine` decides,
and the platform delivery stays in ``apps.inbox.services`` so the 24-hour /
human-agent window checks are never bypassed.
"""

import uuid

from django.db import models

from apps.common.managers import WorkspaceScopedModel


class AutomationRule(WorkspaceScopedModel):
    """One trigger → action pair for a social account."""

    class Trigger(models.TextChoices):
        COMMENT = "comment", "Comment"
        DM = "dm", "Direct message"
        ANY = "any", "Comment or DM"

    class MatchMode(models.TextChoices):
        KEYWORD = "keyword", "Contains a keyword"
        REGEX = "regex", "Matches a regular expression"
        ANY = "any", "Any message"

    class Action(models.TextChoices):
        REPLY = "reply", "Send a reply"
        LINK = "link", "Send a reply with a link"
        HANDOFF = "handoff", "Hand straight to a person"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    #: Null means "every connected account in this workspace".
    social_account = models.ForeignKey(
        "social_accounts.SocialAccount",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="automation_rules",
    )
    name = models.CharField(max_length=100)
    trigger = models.CharField(max_length=10, choices=Trigger.choices, default=Trigger.ANY)
    match_mode = models.CharField(max_length=10, choices=MatchMode.choices, default=MatchMode.KEYWORD)
    #: Lower-cased keyword list, or regex sources when match_mode is regex.
    patterns = models.JSONField(default=list, blank=True)
    action = models.CharField(max_length=10, choices=Action.choices, default=Action.REPLY)
    reply_text = models.TextField(max_length=2000, blank=True, default="")
    link_url = models.URLField(max_length=500, blank=True, default="")
    #: Hours before the same contact may trigger this rule again.
    cooldown_hours = models.PositiveSmallIntegerField(default=24)
    #: Per-rule ceiling per calendar day, protects the account from a runaway loop.
    daily_cap = models.PositiveSmallIntegerField(default=50)
    priority = models.PositiveSmallIntegerField(default=100, help_text="Lower runs first")
    is_enabled = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("priority", "created_at")
        indexes = [models.Index(fields=["workspace", "is_enabled", "priority"], name="automation_rule_pick_idx")]

    def __str__(self) -> str:
        return f"{self.name} ({self.get_trigger_display()})"


class AutomationState(models.Model):
    """Where one contact stands with automation on one account."""

    class Stage(models.TextChoices):
        NEW = "new", "New — nothing sent yet"
        AUTO_REPLIED = "auto_replied", "Auto-replied once"
        HANDED_OFF = "handed_off", "Waiting for a person"
        HUMAN_ACTIVE = "human_active", "A person is replying"
        OPTED_OUT = "opted_out", "Opted out"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="automation_states")
    social_account = models.ForeignKey(
        "social_accounts.SocialAccount", on_delete=models.CASCADE, related_name="automation_states"
    )
    #: The platform-side identity of the buyer (handle, PSID, IGSID...).
    contact_key = models.CharField(max_length=191)
    stage = models.CharField(max_length=14, choices=Stage.choices, default=Stage.NEW)
    inbound_count = models.PositiveIntegerField(default=0)
    last_rule = models.ForeignKey(
        AutomationRule, null=True, blank=True, on_delete=models.SET_NULL, related_name="states"
    )
    auto_replied_at = models.DateTimeField(null=True, blank=True)
    handed_off_at = models.DateTimeField(null=True, blank=True)
    human_handled_at = models.DateTimeField(null=True, blank=True)
    opted_out_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("social_account", "contact_key"), name="automation_state_unique_contact")
        ]
        indexes = [models.Index(fields=["workspace", "stage"], name="automation_state_stage_idx")]

    def __str__(self) -> str:
        return f"{self.contact_key} · {self.get_stage_display()}"


class AutomationRun(models.Model):
    """Audit row: what the engine decided for one inbound message."""

    class Decision(models.TextChoices):
        AUTO_REPLIED = "auto_replied", "Auto-replied"
        HANDOFF = "handoff", "Handed to a person"
        HUMAN_MODE = "human_mode", "Person already handling"
        NO_MATCH = "no_match", "No rule matched"
        DISABLED = "disabled", "Automation disabled"
        OPTED_OUT = "opted_out", "Contact opted out"
        RATE_LIMITED = "rate_limited", "Cooldown or daily cap"
        FAILED = "failed", "Reply failed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="automation_runs")
    message = models.ForeignKey(
        "inbox.InboxMessage", null=True, blank=True, on_delete=models.SET_NULL, related_name="automation_runs"
    )
    rule = models.ForeignKey(AutomationRule, null=True, blank=True, on_delete=models.SET_NULL, related_name="runs")
    state = models.ForeignKey(AutomationState, null=True, blank=True, on_delete=models.SET_NULL, related_name="runs")
    decision = models.CharField(max_length=14, choices=Decision.choices)
    reply_body = models.TextField(blank=True, default="")
    error = models.CharField(max_length=500, blank=True, default="")
    #: Idempotency key: one decision per inbound message.
    dedupe_key = models.CharField(max_length=191, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at",)
        indexes = [models.Index(fields=["workspace", "decision", "-created_at"], name="automation_run_decision_idx")]
