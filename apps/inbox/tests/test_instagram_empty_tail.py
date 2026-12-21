"""Initial Instagram history: an empty tail does not cover new arrivals at the head."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from apps.inbox.models import InboxMessage, InboxSLAConfig
from apps.inbox.tests import test_instagram_recovery as fx
from apps.inbox.tests.test_instagram_boundaries import cycle
from apps.inbox.tests.test_instagram_poll_status import message
from apps.social_accounts.models import SocialAccount
from providers.meta_messaging import InstagramMessageBatch

pytestmark = pytest.mark.django_db
connection = fx.connection


@pytest.mark.parametrize("channel", ["dm", "comment"])
@pytest.mark.parametrize(
    "outcome,next_page", [("partial", {"more": True}), ("timeout", {"more": True}), ("timeout", None), ("partial", {})]
)
def test_new_arrival_on_already_read_page_after_empty_tail(connection, channel, outcome, next_page):
    InboxSLAConfig.objects.create(workspace=connection.workspace, is_active=True, target_response_minutes=20)
    begin = timezone.now() - timedelta(hours=4)
    with patch("providers.instagram_poll.datetime") as clock:
        clock.now.return_value = begin - timedelta(days=1)
        assert cycle(connection, channel, []) == ([], [])
        prior = connection.instagram_polls.get(channel=channel).last_success_at
        clock.now.return_value = begin
        partial = InstagramMessageBatch([], outcome=outcome, poll_state=next_page)
        assert cycle(connection, channel, partial) == ([], [])
        row = connection.instagram_polls.get(channel=channel)
        assert row.last_success_at == prior and row.outcome == outcome and not row.received_any
        clock.now.return_value = begin + timedelta(hours=3)
        assert cycle(connection, channel, InstagramMessageBatch([], poll_state={})) == ([], [])
        row.refresh_from_db()
        assert row.outcome == "success" and row.last_success_at == begin and not row.history_complete
        assert not row.continuation and not row.sweep_started_at and not row.received_any
        assert not InboxMessage.objects.filter(social_account=connection).exists()
    account = SocialAccount.objects.get(pk=connection.pk)
    inbound = [message("old", channel, 500), message("during-pause", channel, 133)]
    assert cycle(account, channel, inbound) == (["during-pause"], ["during-pause"])
    assert cycle(account, channel, inbound) == ([], [])
    stored = InboxMessage.objects.filter(social_account=account)
    assert stored.count() == 2 and stored.get(platform_message_id="old").extra["ig_silent_history"]
    assert stored.get(platform_message_id="during-pause").extra["sla_notified"]
    row.refresh_from_db()
    assert row.history_complete and row.received_any and row.last_success_at > begin and not row.sweep_started_at


def read_page(account, channel, phase):
    """Use the ordinary provider pagination code with a synthetic, local transport."""
    from unittest.mock import Mock
    from urllib.parse import parse_qs, urlsplit

    from providers.instagram import BASE_URL
    from providers.instagram_login import API_BASE

    reader = fx.provider(account)
    linked = account.platform == "instagram"
    base = BASE_URL if linked else API_BASE
    legacy_dm = linked and channel == "dm"
    if channel == "dm":
        reader._fetch_media_comments = Mock(return_value=[])
        if legacy_dm:
            reader.credentials["instagram_dm_poll_state"] = account.instagram_dm_poll_state
    else:
        reader._fetch_direct_messages = Mock(return_value=[])
    edge = "messages" if channel == "dm" else "comments"
    make = fx.sample_dm if channel == "dm" else fx.comment
    seen = []

    def transport(method, url, **kwargs):
        assert method == "GET" and url.startswith(base + "/")
        parts = urlsplit(url)
        if legacy_dm and parts.path.endswith("/conversations"):
            return fx.response({"data": [{"id": "thread"}]})
        after = (kwargs.get("params") or {}).get("after") or parse_qs(parts.query).get("after", [None])[0]
        if after:
            seen.append("tail")
            assert after == "next"
            if phase == "pause":
                raise TimeoutError("paused fixture")
            return fx.response({"data": []})
        seen.append("root")
        items = []
        if phase == "pause":
            items = [{**make("self", 400), "from": {"id": "own"}}]
        if phase == "back":
            items = [make("old-history", 510), make("new-in-gap", 139)]
        leaf = {"data": items}
        if phase == "pause":
            leaf["paging"] = {"next": f"{base}/thread/{edge}?after=next", "cursors": {"after": "next"}}
        if legacy_dm:
            return fx.response(leaf)
        return fx.response({"data": [{"id": "thread", edge: leaf}]})

    reader._request = Mock(side_effect=transport)
    calls = fx.sync_one(account, reader, cycle=True)
    expected = {"pause": ["root", "tail"], "resume": ["tail"]}.get(phase, ["root"])
    assert seen == expected
    return calls


@pytest.mark.parametrize("channel", ["dm", "comment"])
@pytest.mark.parametrize("second_empty", [False, True])
def test_real_pagination_own_only_then_empty_tail_then_head(connection, channel, second_empty):
    InboxSLAConfig.objects.create(workspace=connection.workspace, is_active=True, target_response_minutes=20)
    start = timezone.now() - timedelta(hours=4)
    with patch("providers.instagram_poll.datetime") as clock:
        clock.now.return_value = start - timedelta(days=1)
        assert read_page(connection, channel, "empty") == ([], [])
        row = connection.instagram_polls.get(channel=channel)
        prior = row.last_success_at
        clock.now.return_value = start
        assert read_page(connection, channel, "pause") == ([], [])
        row.refresh_from_db()
        assert row.outcome == "timeout" and row.last_success_at == prior and not row.received_any
        assert row.continuation or (channel == "dm" and connection.instagram_dm_poll_state)
        clock.now.return_value = start + timedelta(hours=3)
        fresh = SocialAccount.objects.get(pk=connection.pk)
        assert read_page(fresh, channel, "resume") == ([], [])
        row.refresh_from_db()
        assert (
            row.outcome == "success" and row.last_success_at == start and row.last_attempt_at == clock.now.return_value
        )
        assert not row.sweep_started_at and not row.continuation and not row.history_complete and not row.received_any
        if channel == "dm":
            assert not fresh.instagram_dm_poll_state
        if second_empty:
            clock.now.return_value = start + timedelta(minutes=195)
            assert read_page(fresh, channel, "empty") == ([], [])
            row.refresh_from_db()
            assert row.last_success_at == clock.now.return_value and not row.history_complete
    assert not InboxMessage.objects.filter(social_account=connection).exists()
    fresh = SocialAccount.objects.get(pk=connection.pk)
    assert read_page(fresh, channel, "back") == (["new-in-gap"], ["new-in-gap"])
    assert read_page(fresh, channel, "back") == ([], [])
    saved = InboxMessage.objects.filter(social_account=connection)
    assert set(saved.values_list("platform_message_id", flat=True)) == {"old-history", "new-in-gap"}
    assert saved.count() == 2 and saved.get(platform_message_id="old-history").extra["ig_silent_history"]
    incoming = saved.get(platform_message_id="new-in-gap")
    assert "ig_silent_history" not in incoming.extra and incoming.extra["sla_notified"]
    row.refresh_from_db()
    assert row.history_complete and row.received_any and row.failures == 1 and row.consecutive_failures == 0


@pytest.mark.parametrize("edge", ["dm", "comment"])
def test_empty_restarts_keep_only_the_interrupted_stream_window(connection, edge):
    from apps.inbox.instagram import read_window

    other = "comment" if edge == "dm" else "dm"
    InboxSLAConfig.objects.create(workspace=connection.workspace, is_active=True, target_response_minutes=20)
    now = timezone.now()
    start = now - timedelta(hours=6)
    with patch("providers.instagram_poll.datetime") as clock:
        for begin in (start, now - timedelta(minutes=90)):
            clock.now.return_value = begin
            assert cycle(connection, edge, InstagramMessageBatch([], outcome="partial", poll_state={"more": True})) == (
                [],
                [],
            )
            clock.now.return_value = begin + timedelta(minutes=20)
            assert cycle(connection, edge, InstagramMessageBatch([], poll_state={})) == ([], [])
            row = connection.instagram_polls.get(channel=edge)
            assert row.last_success_at == begin and not row.sweep_started_at and not row.history_complete
    # No interrupted import for the other stream: do not alert on its old backlog.
    assert cycle(connection, other, [message("unrelated-history", other, 200)]) == ([], [])
    assert read_window(connection).history_start == {edge: start}
    items = [message("missed-at-head", edge, 200), message("older", edge, 500)]
    assert cycle(connection, edge, items) == (["missed-at-head"], ["missed-at-head"])
    assert cycle(connection, edge, items) == ([], [])
    poll = read_window(connection)
    assert not poll.history_start and poll.initialized == {edge, other}
    historical = InboxMessage.objects.filter(social_account=connection, extra__ig_silent_history=True)
    assert set(historical.values_list("platform_message_id", flat=True)) == {"unrelated-history", "older"}
