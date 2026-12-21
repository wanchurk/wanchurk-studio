"""Synthetic multi-round recovery and notification boundaries for both logins."""

from datetime import timedelta
from unittest.mock import Mock, patch

import pytest
from django.utils import timezone

from apps.inbox.models import InboxMessage, InboxSLAConfig
from apps.inbox.tests import test_instagram_recovery as fx
from apps.inbox.tests.test_instagram_poll_status import message
from providers.meta_messaging import InstagramMessageBatch

pytestmark = pytest.mark.django_db
connection = fx.connection


def cycle(account, channel, results):
    reader = fx.provider(account)
    reader._fetch_direct_messages = Mock(return_value=results if channel == "dm" else [])
    reader._fetch_media_comments = Mock(return_value=results if channel == "comment" else [])
    return fx.sync_one(account, reader, cycle=True)


@pytest.mark.parametrize("edge", ["dm", "comment"])
@pytest.mark.parametrize(
    "outcome,cursor", [("partial", {"unfinished": ["thread"]}), ("timeout", None), ("partial", {})]
)
def test_paused_initial_read_separates_late_arrivals_from_history(connection, edge, outcome, cursor):
    from apps.social_accounts.models import SocialAccount

    InboxSLAConfig.objects.create(workspace=connection.workspace, is_active=True, target_response_minutes=20)
    # Make only the synthetic provider's previous attempt times old. Local
    # wall time is unchanged, including the real deadline comparison.
    begin = timezone.now() - timedelta(hours=4)
    with patch("providers.instagram_poll.datetime") as real_read:
        real_read.now.return_value = begin - timedelta(minutes=10)
        assert cycle(connection, edge, []) == ([], [])
        mark = connection.instagram_polls.get(channel=edge).last_success_at
        assert mark == begin - timedelta(minutes=10)
        real_read.now.return_value = begin
        batch = InstagramMessageBatch([message("old-first", edge, 590)], outcome=outcome, poll_state=cursor)
        assert cycle(connection, edge, batch) == ([], [])
    progress = connection.instagram_polls.get(channel=edge)
    assert progress.outcome == outcome and progress.last_success_at == mark
    resumed = SocialAccount.objects.get(pk=connection.pk)
    items = [message("historical", edge, 460), message("during-delay", edge, 140)]
    assert cycle(resumed, edge, items) == (["during-delay"], ["during-delay"])
    assert cycle(resumed, edge, items) == ([], [])
    saved = InboxMessage.objects.filter(social_account=resumed)
    assert saved.count() == 3
    assert set(saved.filter(extra__ig_silent_history=True).values_list("platform_message_id", flat=True)) == {
        "old-first",
        "historical",
    }
    assert saved.get(platform_message_id="during-delay").extra["sla_notified"]
    progress.refresh_from_db()
    assert progress.history_complete and not progress.sweep_started_at


@pytest.mark.parametrize("edge", ["dm", "comment"])
def test_manual_end_is_fixed_at_start_and_live_item_stays_eligible(connection, edge):
    # A real backfill has a single cut, not a new upper bound per page.
    end = timezone.now() - timedelta(minutes=150)
    InboxSLAConfig.objects.create(workspace=connection.workspace, is_active=True, target_response_minutes=20)
    p = fx.provider(connection)
    start = message("first", edge, 500)
    tail = message("tail", edge, 300)
    boundary = message("boundary", edge)
    boundary.timestamp = end
    live = message("delayed", edge, 92)
    before = message("too-old", edge, 1900)
    pages = [
        InstagramMessageBatch([before, start], poll_state={"next": "tail"}),
        InstagramMessageBatch([tail, boundary, live]),
    ]
    p._fetch_direct_messages = Mock(side_effect=pages if edge == "dm" else None, return_value=[])
    p._fetch_media_comments = Mock(side_effect=pages if edge == "comment" else None, return_value=[])
    with patch("apps.inbox.management.commands.backfill_inbox.timezone") as command_clock:
        command_clock.now.side_effect = [end, timezone.now(), timezone.now()]
        out, err = fx.manual(connection, p, days=1)
        assert command_clock.now.call_count == 1
    saved = InboxMessage.objects.filter(social_account=connection)
    assert set(saved.values_list("platform_message_id", flat=True)) == {"first", "tail"}
    assert "2 messages" in out and not err and not connection.instagram_polls.exists()
    assert saved.filter(extra__ig_silent_history=True).count() == 2
    # A regular scan was underway before the manual job and had not fetched
    # these items. It must own the two new notifications including the boundary.
    with patch("providers.instagram_poll.datetime") as first:
        first.now.return_value = end - timedelta(minutes=5)
        assert cycle(
            connection, edge, InstagramMessageBatch([start], outcome="partial", poll_state={"remaining": True})
        ) == ([], [])
    arrivals, overdue = cycle(connection, edge, [tail, boundary, live])
    assert sorted(arrivals) == sorted(overdue) == ["boundary", "delayed"]
    assert cycle(connection, edge, [tail, boundary, live]) == ([], [])
    assert saved.count() == 4 and saved.filter(extra__ig_silent_history=True).count() == 2


def test_new_comment_created_during_page_five_is_not_manually_consumed(connection):
    calls = []
    p = fx.walk_reader(connection, "comments", calls)
    read = p._request.side_effect

    def fetch(method, url, **kwargs):
        page = read(method, url, **kwargs).json()
        if calls[-1][0] < 5:
            records = page["data"][0]["comments"]["data"] if calls[-1][0] == 1 else page["data"]
            for item in records:
                item["timestamp"] = (timezone.now() - timedelta(minutes=10)).isoformat()
        return fx.response(page)

    p._request = Mock(side_effect=fetch)
    out, err = fx.manual(connection, p)
    assert not err and "4 messages" in out
    assert [k for k, _ in calls] == [1, 2, 3, 4, 5]
    saved = InboxMessage.objects.filter(social_account=connection)
    assert set(saved.values_list("platform_message_id", flat=True)) == {
        "comments-1",
        "comments-2",
        "comments-3",
        "comments-4",
    }
    assert cycle(connection, "comment", [message("comments-5", "comment")]) == (["comments-5"], [])
    assert saved.count() == 5


def fallback(connection, edge, calls, *, stop=False, full=False):
    p = fx.walk_reader(connection, edge, calls, stop=stop, leak_probe=True)
    read = p._request.side_effect

    def respond(method, url, **kw):
        if "replies.limit(" in (kw.get("params") or {}).get("fields", "") and not full:
            raise fx.APIError("fixture declined reply expansion", status_code=400)
        return read(method, url, **kw)

    p._request = Mock(side_effect=respond)
    return p


@pytest.mark.parametrize("edge", ["media", "comments"])
@pytest.mark.parametrize("stall", [False, True])
def test_degraded_field_walk_keeps_useful_page_without_reporting_success(connection, edge, stall):
    import json

    assert cycle(connection, "comment", []) == ([], [])
    row = connection.instagram_polls.get(channel="comment")
    last = row.last_success_at
    calls = []
    fx.sync_one(connection, fallback(connection, edge, calls))
    row.refresh_from_db()
    assert [p for p, _ in calls] == [1, 2, 3, 4]
    assert row.last_success_at == last and row.outcome == "partial"
    fx.sync_one(connection, fallback(connection, edge, calls, stop=stall))
    row.refresh_from_db()
    assert [p for p, _ in calls] == [1, 2, 3, 4, 5]
    assert row.last_success_at == last and not row.history_complete
    if stall:
        assert row.outcome == "timeout" and row.continuation
        assert "fixture-never-forward" not in json.dumps(row.continuation) and "https://" not in json.dumps(
            row.continuation
        )
        fx.sync_one(connection, fallback(connection, edge, calls))
        row.refresh_from_db()
        assert [p for p, _ in calls] == [1, 2, 3, 4, 5, 5]
    assert row.outcome == "partial" and not row.continuation and row.last_success_at == last
    saved = InboxMessage.objects.filter(social_account=connection, message_type="comment")
    assert saved.count() == 5 and set(saved.values_list("platform_message_id", flat=True)) == {
        f"{edge}-{i}" for i in range(1, 6)
    }
    assert all("fixture-never-forward" not in url for _, url in calls)
    # Continue to treat the missing replies as a gap. A complete retry must
    # cover the first page too, even though the top-level records now exist.
    attempts = []
    fx.sync_one(connection, fallback(connection, edge, attempts, full=True))
    row.refresh_from_db()
    assert row.outcome == "partial" and row.last_success_at == last
    fx.sync_one(connection, fallback(connection, edge, attempts, full=True))
    row.refresh_from_db()
    assert row.outcome == "success" and row.last_success_at > last and row.history_complete
    assert [p for p, _ in attempts] == [1, 2, 3, 4, 5] and saved.count() == 5


def test_degraded_manual_walk_imports_fifth_page_but_reports_reply_gap(connection):
    calls = []
    original = fx.comment

    def past(key, minutes=0):
        return original(key, minutes=20)

    with patch.object(fx, "comment", side_effect=past):
        fx.manual(connection, fallback(connection, "comments", calls), fails=True)
    assert [n for n, _ in calls] == [1, 2, 3, 4, 5]
    assert not connection.instagram_polls.exists()
    assert InboxMessage.objects.filter(social_account=connection, extra__ig_silent_history=True).count() == 5
