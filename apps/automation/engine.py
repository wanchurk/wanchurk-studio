"""The automation state machine.

One inbound message is answered at most once. The moment the buyer writes again
the thread is handed to a person, which is the behaviour the product asks for:
auto-reply + tell the team, then stay out of the way.

Sending goes through ``apps.inbox.services.send_reply`` so the 24-hour window
and Human Agent rules still apply — automation is not a bypass.
"""

from __future__ import annotations

import logging
import re
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.inbox.models import InboxMessage
from apps.inbox.services import send_reply

from .models import AutomationRule, AutomationRun, AutomationState

logger = logging.getLogger(__name__)

#: Phrases that must always end automation, whatever the rules say.
OPT_OUT_PATTERNS = (
    "stop",
    "unsubscribe",
    "opt out",
    "quit",
    "退订",
    "取消订阅",
    "不要再发",
    "别发了",
)

COMMENT_TYPES = {InboxMessage.MessageType.COMMENT, InboxMessage.MessageType.MENTION}


def _contact_key(message: InboxMessage) -> str:
    """Stable buyer identity on this account.

    The platform id is preferred; a handle is the fallback, and the display name
    is the last resort so a thread without ids still gets one state row rather
    than one per message.
    """
    return (
        str(message.extra.get("sender_id") or "")
        or message.sender_handle
        or message.sender_name
        or str(message.platform_message_id)
    )[:191]


def _is_opt_out(body: str) -> bool:
    text = (body or "").strip().lower()
    if not text:
        return False
    return any(text == pattern or text.startswith(pattern + " ") for pattern in OPT_OUT_PATTERNS)


def _trigger_matches(rule: AutomationRule, message: InboxMessage) -> bool:
    if rule.trigger == AutomationRule.Trigger.ANY:
        return True
    if rule.trigger == AutomationRule.Trigger.COMMENT:
        return message.message_type in COMMENT_TYPES
    return message.message_type == InboxMessage.MessageType.DM


def _pattern_matches(rule: AutomationRule, body: str) -> bool:
    if rule.match_mode == AutomationRule.MatchMode.ANY:
        return True
    text = (body or "").lower()
    for pattern in rule.patterns or []:
        if rule.match_mode == AutomationRule.MatchMode.KEYWORD:
            if str(pattern).lower() in text:
                return True
        else:
            try:
                if re.search(pattern, body or "", re.IGNORECASE):
                    return True
            except re.error:
                logger.warning("Automation rule %s has an invalid regex: %r", rule.pk, pattern)
    return False


def pick_rule(message: InboxMessage) -> AutomationRule | None:
    """First enabled rule, in priority order, that claims this message."""
    candidates = (
        AutomationRule.objects.for_workspace(message.workspace_id)
        .filter(is_enabled=True)
        .filter(models_q_account(message))
        .order_by("priority", "created_at")
    )
    for rule in candidates:
        if _trigger_matches(rule, message) and _pattern_matches(rule, message.body):
            return rule
    return None


def models_q_account(message: InboxMessage):
    from django.db.models import Q

    return Q(social_account_id=message.social_account_id) | Q(social_account__isnull=True)


def _within_limits(rule: AutomationRule, state: AutomationState, now) -> bool:
    if (
        rule.cooldown_hours
        and state.auto_replied_at
        and now - state.auto_replied_at < timedelta(hours=rule.cooldown_hours)
    ):
        return False
    if rule.daily_cap:
        sent_today = AutomationRun.objects.filter(
            rule=rule,
            decision=AutomationRun.Decision.AUTO_REPLIED,
            created_at__date=now.date(),
        ).count()
        if sent_today >= rule.daily_cap:
            return False
    return True


def _notify_team(message: InboxMessage, *, title: str, body: str) -> None:
    """Tell the people who can act. Never raises into the caller."""
    try:
        from apps.members.models import WorkspaceMembership
        from apps.notifications.engine import notify
        from apps.notifications.models import EventType

        members = (
            WorkspaceMembership.objects.filter(
                workspace_id=message.workspace_id, workspace_role__in=("owner", "manager")
            )
            .select_related("user")
            .order_by("created_at")[:5]
        )
        for membership in members:
            notify(
                membership.user,
                EventType.NEW_INBOX_MESSAGE,
                title=title,
                body=body,
                data={"inbox_message_id": str(message.pk)},
            )
    except Exception:  # noqa: BLE001 - a notification must never break automation
        logger.exception("Automation notification failed for message %s", message.pk)


def _record(
    message: InboxMessage,
    *,
    decision: str,
    rule: AutomationRule | None = None,
    state: AutomationState | None = None,
    reply_body: str = "",
    error: str = "",
) -> AutomationRun:
    return AutomationRun.objects.create(
        workspace_id=message.workspace_id,
        message=message,
        rule=rule,
        state=state,
        decision=decision,
        reply_body=reply_body[:2000],
        error=error[:500],
        dedupe_key=f"inbox:{message.pk}"[:191],
    )


@transaction.atomic
def handle_inbound_message(message: InboxMessage, *, now=None) -> AutomationRun:
    """Decide what automation does with one inbound message.

    Idempotent: a second call for the same message returns the first decision
    instead of replying twice, which is what makes webhook retries safe.
    """
    now = now or timezone.now()

    existing = AutomationRun.objects.filter(dedupe_key=f"inbox:{message.pk}"[:191]).first()
    if existing:
        return existing

    if not getattr(settings, "DM_AUTOMATION_ENABLED", False):
        return _record(message, decision=AutomationRun.Decision.DISABLED)

    state, _ = AutomationState.objects.get_or_create(
        social_account_id=message.social_account_id,
        contact_key=_contact_key(message),
        defaults={"workspace_id": message.workspace_id},
    )
    state.inbound_count += 1

    if _is_opt_out(message.body):
        state.stage = AutomationState.Stage.OPTED_OUT
        state.opted_out_at = now
        state.save(update_fields=["stage", "opted_out_at", "inbound_count", "updated_at"])
        return _record(message, decision=AutomationRun.Decision.OPTED_OUT, state=state)

    if state.stage == AutomationState.Stage.OPTED_OUT:
        state.save(update_fields=["inbound_count", "updated_at"])
        return _record(message, decision=AutomationRun.Decision.OPTED_OUT, state=state)

    if state.stage in (AutomationState.Stage.HANDED_OFF, AutomationState.Stage.HUMAN_ACTIVE):
        state.save(update_fields=["inbound_count", "updated_at"])
        _notify_team(
            message,
            title="Buyer replied — a person needs to answer",
            body=(message.body or "")[:300],
        )
        return _record(message, decision=AutomationRun.Decision.HUMAN_MODE, state=state)

    if state.stage == AutomationState.Stage.AUTO_REPLIED:
        # The buyer wrote again after our automatic answer: this thread is a
        # person's job from here on, per the agreed rule.
        state.stage = AutomationState.Stage.HANDED_OFF
        state.handed_off_at = now
        state.save(update_fields=["stage", "handed_off_at", "inbound_count", "updated_at"])
        _notify_team(
            message,
            title="Automation handed over — buyer replied again",
            body=(message.body or "")[:300],
        )
        return _record(message, decision=AutomationRun.Decision.HANDOFF, state=state)

    rule = pick_rule(message)
    if rule is None:
        state.save(update_fields=["inbound_count", "updated_at"])
        return _record(message, decision=AutomationRun.Decision.NO_MATCH, state=state)

    if not _within_limits(rule, state, now):
        state.save(update_fields=["inbound_count", "updated_at"])
        return _record(message, decision=AutomationRun.Decision.RATE_LIMITED, rule=rule, state=state)

    if rule.action == AutomationRule.Action.HANDOFF:
        state.stage = AutomationState.Stage.HANDED_OFF
        state.handed_off_at = now
        state.last_rule = rule
        state.save(update_fields=["stage", "handed_off_at", "last_rule", "inbound_count", "updated_at"])
        _notify_team(message, title=f"Rule '{rule.name}' handed this buyer to a person", body=message.body[:300])
        return _record(message, decision=AutomationRun.Decision.HANDOFF, rule=rule, state=state)

    body = rule.reply_text or ""
    if rule.action == AutomationRule.Action.LINK and rule.link_url:
        body = f"{body}\n{rule.link_url}".strip()

    try:
        send_reply(message=message, body=body)
    except Exception as exc:  # noqa: BLE001 - recorded, the team is told instead of silently dropping
        state.last_rule = rule
        state.save(update_fields=["last_rule", "inbound_count", "updated_at"])
        _notify_team(message, title=f"Auto-reply failed for rule '{rule.name}'", body=str(exc)[:300])
        return _record(
            message,
            decision=AutomationRun.Decision.FAILED,
            rule=rule,
            state=state,
            reply_body=body,
            error=f"{type(exc).__name__}: {exc}",
        )

    state.stage = AutomationState.Stage.AUTO_REPLIED
    state.auto_replied_at = now
    state.last_rule = rule
    state.save(update_fields=["stage", "auto_replied_at", "last_rule", "inbound_count", "updated_at"])
    _notify_team(message, title="Auto-replied — watch for the buyer's next message", body=(message.body or "")[:300])
    return _record(
        message,
        decision=AutomationRun.Decision.AUTO_REPLIED,
        rule=rule,
        state=state,
        reply_body=body,
    )


def mark_human_reply(message: InboxMessage, *, now=None) -> AutomationState | None:
    """Called when a person answers: automation stays out of this thread for good."""
    now = now or timezone.now()
    state = AutomationState.objects.filter(
        social_account_id=message.social_account_id, contact_key=_contact_key(message)
    ).first()
    if state is None:
        return None
    state.stage = AutomationState.Stage.HUMAN_ACTIVE
    state.human_handled_at = now
    state.save(update_fields=["stage", "human_handled_at", "updated_at"])
    return state
