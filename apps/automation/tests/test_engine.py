"""The auto-reply state machine: reply once, then hand over to a person."""

import pytest
from django.utils import timezone

from apps.automation import engine
from apps.automation.models import AutomationRule, AutomationRun, AutomationState
from apps.inbox.models import InboxMessage, InboxReply
from apps.members.models import WorkspaceMembership
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def automation_on(settings):
    settings.DM_AUTOMATION_ENABLED = True


@pytest.fixture
def workspace(organization):
    return Workspace.objects.create(name="Automation", organization=organization)


@pytest.fixture
def account(workspace):
    return SocialAccount.objects.create(
        workspace=workspace,
        platform="facebook",
        account_platform_id="page-auto",
        account_name="Aura Carry US",
        oauth_access_token="tok",
    )


@pytest.fixture
def sent(monkeypatch):
    """Capture what automation tried to send instead of hitting a platform."""
    calls = []

    def fake_send(*, message, body, author=None, origin=None):
        calls.append({"message": message, "body": body})
        return InboxReply(inbox_message=message, body=body)

    monkeypatch.setattr(engine, "send_reply", fake_send)
    return calls


@pytest.fixture
def notified(monkeypatch):
    captured = []

    def fake_notify(user, event_type, title, body="", data=None):
        captured.append({"user": user, "title": title, "body": body})
        return None

    monkeypatch.setattr("apps.notifications.engine.notify", fake_notify)
    return captured


def _message(account, index=1, body="What is the price of this bag?", sender="buyer-1", kind="dm"):
    return InboxMessage.objects.create(
        workspace=account.workspace,
        social_account=account,
        platform_message_id=f"pm-{index}",
        message_type=kind,
        sender_name="Buyer",
        sender_handle=sender,
        body=body,
        extra={"sender_id": sender},
        received_at=timezone.now(),
    )


def _rule(account, **overrides):
    payload = {
        "workspace": account.workspace,
        "social_account": account,
        "name": "Price question",
        "trigger": AutomationRule.Trigger.ANY,
        "match_mode": AutomationRule.MatchMode.KEYWORD,
        "patterns": ["price", "价格"],
        "action": AutomationRule.Action.REPLY,
        "reply_text": "Our catalog and prices are here.",
    }
    payload.update(overrides)
    return AutomationRule.objects.create(**payload)


class TestDisabled:
    def test_nothing_is_sent_when_the_flag_is_off(self, settings, account, sent):
        settings.DM_AUTOMATION_ENABLED = False
        run = engine.handle_inbound_message(_message(account))
        assert run.decision == AutomationRun.Decision.DISABLED
        assert sent == []


class TestAutoReply:
    def test_a_matching_keyword_gets_one_reply(self, account, sent):
        rule = _rule(account)
        run = engine.handle_inbound_message(_message(account, body="What is the PRICE?"))
        assert run.decision == AutomationRun.Decision.AUTO_REPLIED
        assert run.rule == rule
        assert len(sent) == 1
        assert "catalog" in sent[0]["body"]

    def test_state_records_the_reply_time(self, account, sent):
        _rule(account)
        run = engine.handle_inbound_message(_message(account))
        assert run.decision == AutomationRun.Decision.AUTO_REPLIED, run.decision
        state = AutomationState.objects.get()
        assert state.stage == AutomationState.Stage.AUTO_REPLIED
        assert state.auto_replied_at is not None
        assert state.inbound_count == 1

    def test_a_link_action_appends_the_url(self, account, sent):
        _rule(account, action=AutomationRule.Action.LINK, link_url="https://shop.test/catalog")
        engine.handle_inbound_message(_message(account))
        assert sent[0]["body"].endswith("https://shop.test/catalog")

    def test_the_team_is_notified(self, account, sent, notified, org_owner):
        WorkspaceMembership.objects.create(user=org_owner, workspace=account.workspace, workspace_role="manager")
        _rule(account)
        engine.handle_inbound_message(_message(account))
        assert notified, "the team should be told an automatic reply went out"
        assert "Auto-replied" in notified[0]["title"]

    def test_a_second_call_for_the_same_message_does_not_reply_twice(self, account, sent):
        _rule(account)
        message = _message(account)
        first = engine.handle_inbound_message(message)
        second = engine.handle_inbound_message(message)
        assert first.pk == second.pk
        assert len(sent) == 1
        assert AutomationRun.objects.count() == 1


class TestHandoff:
    def test_the_buyer_writing_again_switches_to_a_person(self, account, sent):
        _rule(account)
        engine.handle_inbound_message(_message(account, index=1))
        run = engine.handle_inbound_message(_message(account, index=2, body="and shipping?"))
        assert run.decision == AutomationRun.Decision.HANDOFF
        assert len(sent) == 1, "automation must not answer the second message"
        state = AutomationState.objects.get()
        assert state.stage == AutomationState.Stage.HANDED_OFF
        assert state.handed_off_at is not None

    def test_a_third_message_stays_with_the_person(self, account, sent):
        _rule(account)
        engine.handle_inbound_message(_message(account, index=1))
        engine.handle_inbound_message(_message(account, index=2))
        run = engine.handle_inbound_message(_message(account, index=3))
        assert run.decision == AutomationRun.Decision.HUMAN_MODE
        assert len(sent) == 1

    def test_a_human_reply_locks_the_thread(self, account, sent):
        _rule(account)
        message = _message(account, index=1)
        engine.handle_inbound_message(message)
        engine.mark_human_reply(message)
        run = engine.handle_inbound_message(_message(account, index=2))
        assert run.decision == AutomationRun.Decision.HUMAN_MODE
        assert AutomationState.objects.get().stage == AutomationState.Stage.HUMAN_ACTIVE

    def test_a_handoff_rule_sends_nothing(self, account, sent):
        _rule(
            account, name="Angry buyer", match_mode=AutomationRule.MatchMode.ANY, action=AutomationRule.Action.HANDOFF
        )
        run = engine.handle_inbound_message(_message(account, body="this is broken"))
        assert run.decision == AutomationRun.Decision.HANDOFF
        assert sent == []


class TestOptOut:
    @pytest.mark.parametrize("body", ["STOP", "stop", "退订", "unsubscribe"])
    def test_an_opt_out_word_ends_automation(self, account, sent, body):
        _rule(account, match_mode=AutomationRule.MatchMode.ANY)
        run = engine.handle_inbound_message(_message(account, body=body))
        assert run.decision == AutomationRun.Decision.OPTED_OUT
        assert sent == []
        assert AutomationState.objects.get().stage == AutomationState.Stage.OPTED_OUT

    def test_opt_out_survives_later_messages(self, account, sent):
        _rule(account, match_mode=AutomationRule.MatchMode.ANY)
        engine.handle_inbound_message(_message(account, index=1, body="STOP"))
        run = engine.handle_inbound_message(_message(account, index=2, body="price?"))
        assert run.decision == AutomationRun.Decision.OPTED_OUT
        assert sent == []


class TestLimits:
    def test_no_matching_rule_means_no_reply(self, account, sent):
        _rule(account)
        run = engine.handle_inbound_message(_message(account, body="hello there"))
        assert run.decision == AutomationRun.Decision.NO_MATCH
        assert sent == []

    def test_the_daily_cap_stops_a_runaway_rule(self, account, sent):
        rule = _rule(account, daily_cap=1)
        engine.handle_inbound_message(_message(account, index=1, sender="a"))
        run = engine.handle_inbound_message(_message(account, index=2, sender="b"))
        assert run.decision == AutomationRun.Decision.RATE_LIMITED
        assert len(sent) == 1
        assert AutomationRun.objects.filter(rule=rule, decision=AutomationRun.Decision.AUTO_REPLIED).count() == 1

    def test_a_cooldown_blocks_a_second_contact_inside_the_window(self, account, sent):
        _rule(account, cooldown_hours=24, daily_cap=100)
        first = _message(account, index=1, sender="x")
        engine.handle_inbound_message(first)
        # A new contact resets the stage but the rule cooldown is per state, so
        # the same contact re-entering after a forced reset must be throttled.
        state = AutomationState.objects.get(contact_key="x")
        state.stage = AutomationState.Stage.NEW
        state.save(update_fields=["stage"])
        run = engine.handle_inbound_message(_message(account, index=2, sender="x"))
        assert run.decision == AutomationRun.Decision.RATE_LIMITED

    def test_a_failing_send_is_recorded_and_reported(self, account, monkeypatch, notified, org_owner):
        WorkspaceMembership.objects.create(user=org_owner, workspace=account.workspace, workspace_role="manager")

        def boom(**kwargs):
            raise RuntimeError("platform refused")

        monkeypatch.setattr(engine, "send_reply", boom)
        _rule(account)
        run = engine.handle_inbound_message(_message(account))
        assert run.decision == AutomationRun.Decision.FAILED
        assert "platform refused" in run.error
        assert any("failed" in n["title"].lower() for n in notified)
        assert AutomationState.objects.get().stage == AutomationState.Stage.NEW


class TestRules:
    def test_a_disabled_rule_is_ignored(self, account, sent):
        _rule(account, is_enabled=False)
        run = engine.handle_inbound_message(_message(account))
        assert run.decision == AutomationRun.Decision.NO_MATCH

    def test_priority_decides_which_rule_wins(self, account, sent):
        _rule(account, name="Late", priority=200, reply_text="late rule")
        _rule(account, name="Early", priority=10, reply_text="early rule")
        engine.handle_inbound_message(_message(account))
        assert sent[0]["body"] == "early rule"

    def test_a_comment_rule_does_not_fire_on_a_direct_message(self, account, sent):
        _rule(account, trigger=AutomationRule.Trigger.COMMENT)
        run = engine.handle_inbound_message(_message(account, kind="dm"))
        assert run.decision == AutomationRun.Decision.NO_MATCH
        assert sent == []

    def test_an_account_scoped_rule_only_runs_on_its_account(self, workspace, account, sent):
        other = SocialAccount.objects.create(
            workspace=workspace,
            platform="facebook",
            account_platform_id="page-2",
            account_name="Other",
            oauth_access_token="t",
        )
        _rule(other)
        run = engine.handle_inbound_message(_message(account))
        assert run.decision == AutomationRun.Decision.NO_MATCH

    def test_a_regex_rule_matches_by_pattern(self, account, sent):
        _rule(account, match_mode=AutomationRule.MatchMode.REGEX, patterns=[r"how much.*bag"])
        run = engine.handle_inbound_message(_message(account, body="How much is that bag?"))
        assert run.decision == AutomationRun.Decision.AUTO_REPLIED
