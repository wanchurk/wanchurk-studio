"""Poll under synthetic in-process reads. No platform transport or notifications."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import pytest
from django.utils import timezone

from apps.inbox.models import InboxMessage
from apps.inbox.tasks import InboxSyncEngine
from apps.social_accounts.models import SocialAccount
from providers.instagram import InstagramProvider
from providers.instagram_login import InstagramLoginProvider
from providers.meta_messaging import fetch_instagram_page_messages

pytestmark = pytest.mark.django_db


@pytest.fixture(params=["instagram", "instagram_login"])
def ig(request, inbox_workspace):
    return SocialAccount.objects.create(
        workspace=inbox_workspace,
        platform=request.param,
        account_platform_id="ig-fixture",
        account_name="Test",
        connection_status="connected",
    )


def message(key, channel, minutes=0):
    return SimpleNamespace(
        platform_message_id=key,
        sender_id="reader",
        sender_name="Reader",
        text="Test",
        timestamp=timezone.now() - timedelta(minutes=minutes),
        message_type=channel,
        extra={},
    )


def sync(ig, dm, comments, *, engine=None):
    provider = SimpleNamespace(
        credentials={},
        _fetch_direct_messages=dm,
        _fetch_media_comments=comments,
        reset_quota_counter=lambda: None,
        last_call_quota_units=0,
    )
    cls = InstagramProvider if ig.platform == "instagram" else InstagramLoginProvider
    provider.get_messages = cls.get_messages.__get__(provider, cls)
    engine = engine or InboxSyncEngine()
    with (
        patch("apps.inbox.tasks.get_provider", return_value=provider),
        patch("apps.publisher.engine._resolve_publish_credentials", return_value={}),
        patch.object(engine, "_notify_new_message") as notify,
    ):
        engine._sync_account(ig)
        ig.refresh_from_db()
        return notify.call_count


def test_timeout_then_older_dm_survives_newer_comment(ig):
    comment = message("comment", "comment")
    dm = message("older", "dm", minutes=15)
    assert sync(ig, Mock(side_effect=httpx.ReadTimeout("fixture")), Mock(return_value=[comment])) == 1
    assert ig.inbox_last_polled_at is not None

    def poll(_access, since):
        return [dm] if since is None or since <= dm.timestamp else []

    sync(ig, poll, Mock(return_value=[comment]))
    assert set(InboxMessage.objects.filter(social_account=ig).values_list("platform_message_id", flat=True)) == {
        "comment",
        "older",
    }
    assert sync(ig, Mock(return_value=[dm]), Mock(return_value=[comment])) == 0
    assert InboxMessage.objects.filter(social_account=ig).count() == 2


def test_page_timeout_keeps_the_completed_page_and_resumes(ig):
    if ig.platform == "instagram_login":
        # Instagram Login uses the conversation edge; its own timeout must not
        # be hidden by a successful (empty) comment response either.
        sync(ig, Mock(side_effect=httpx.ReadTimeout("fixture")), Mock(return_value=[]))
        assert ig.instagram_polls.get(channel="dm").outcome == "timeout"
        assert ig.instagram_polls.get(channel="comment").last_success_at
        return
    calls = []

    def get(method, url, **kwargs):
        assert method == "GET"
        calls.append(url.rsplit("/", 2)[-2])
        assert url.startswith("https://graph.example.com/")
        if url.endswith("/conversations"):
            payload = {"data": [{"id": "one"}, {"id": "two"}]}
        elif len(calls) == 3:
            raise httpx.ReadTimeout("fixture")
        else:
            payload = {
                "data": [
                    {
                        "id": calls[-1],
                        "message": "test",
                        "created_time": timezone.now().isoformat(),
                        "from": {"id": "customer"},
                    }
                ]
            }
        return SimpleNamespace(json=lambda: payload)

    def read(_access, since):
        return fetch_instagram_page_messages(
            get,
            base_url="https://graph.example.com",
            page_id="page",
            owner_id="owner",
            access_token=None,
            poll_state=ig.instagram_dm_poll_state,
        )

    assert sync(ig, read, Mock(return_value=[])) == 1
    assert ig.instagram_dm_poll_state["conversations"] == ["two"]
    report = ig.instagram_polls.get(channel="dm")
    assert report.last_attempt_at and report.last_success_at is None and report.outcome == "timeout"
    assert sync(ig, read, Mock(return_value=[])) == 1
    assert not ig.instagram_dm_poll_state
    assert calls == ["page", "one", "two", "two"]
    assert set(InboxMessage.objects.filter(social_account=ig).values_list("platform_message_id", flat=True)) == {
        "one",
        "two",
    }
    report.refresh_from_db()
    assert report.last_success_at and report.outcome == "success"


@pytest.mark.parametrize("failed", ["dm", "comment"])
def test_independent_clocks_only_after_import(ig, failed, caplog):
    sync(ig, Mock(return_value=[]), Mock(return_value=[]))
    before = {r.channel: r.last_success_at for r in ig.instagram_polls.all()}
    assert set(before) == {"dm", "comment"} and all(before.values())
    failure = Mock(side_effect=httpx.ReadTimeout("private-transient-probe"))
    other = "dm" if failed == "comment" else "comment"
    success = Mock(return_value=[message("ok", other)])
    sync(ig, *((failure, success) if failed == "dm" else (success, failure)))
    rows = {r.channel: r for r in ig.instagram_polls.all()}
    assert rows[failed].outcome == "timeout" and rows[failed].last_success_at == before[failed]
    assert rows[failed].last_attempt_at >= before[failed]
    assert rows[other].outcome == "success" and rows[other].last_success_at >= before[other]
    assert "private-transient-probe" not in caplog.text
    engine = InboxSyncEngine()
    clock = rows[other].last_success_at
    with (
        patch.object(engine, "_upsert_message", side_effect=RuntimeError("offline database")),
        pytest.raises(RuntimeError),
    ):
        empty = Mock(return_value=[])
        sync(ig, *((success, empty) if other == "dm" else (empty, success)), engine=engine)
    rows[other].refresh_from_db()
    assert rows[other].last_success_at == clock and rows[other].outcome == "import_failed"
    assert sync(ig, Mock(return_value=[]), Mock(return_value=[])) == 0
    assert all(
        row.outcome == "success" and row.last_success_at >= before[row.channel] for row in ig.instagram_polls.all()
    )


def test_both_timeout_without_logging_payload_or_success(ig, caplog):
    failure = Mock(side_effect=httpx.ReadTimeout("private-transient-probe"))
    assert sync(ig, failure, failure) == 0
    assert "private-transient-probe" not in caplog.text
    assert (
        ig.instagram_polls.filter(
            outcome="timeout", last_success_at__isnull=True, last_attempt_at__isnull=False
        ).count()
        == 2
    )
    assert not InboxMessage.objects.filter(social_account=ig).exists()


@pytest.mark.parametrize("cursor", [None, "repeated"])
def test_unfinished_page_must_not_clear_last_success(cursor):
    prior = {"owner_id": "owner", "page_id": "page", "conversations": ["conversation"], "message_after": "repeated"}

    def get(*args, **kwargs):
        assert kwargs["params"]["after"] == "repeated"
        return SimpleNamespace(json=lambda: {"data": [], "paging": {"next": "more", "cursors": {"after": cursor}}})

    with pytest.raises(ValueError, match="continuation"):
        fetch_instagram_page_messages(
            get,
            base_url="https://graph.example.com",
            page_id="page",
            owner_id="owner",
            access_token=None,
            poll_state=prior,
        )
    assert prior["conversations"] == ["conversation"] and prior["message_after"] == "repeated"


def test_no_attempt_when_read_access_is_not_available(ig):
    from providers.meta_messaging import InstagramMessageBatch

    ignored = Mock(return_value=InstagramMessageBatch(outcome="unavailable"))
    sync(ig, ignored, Mock(return_value=[]))
    assert not ig.instagram_polls.filter(channel="dm").exists()
    assert ig.instagram_polls.get(channel="comment").last_success_at
    capped = Mock(return_value=InstagramMessageBatch(outcome="partial"))
    sync(ig, capped, Mock(return_value=[]))
    state = ig.instagram_polls.get(channel="dm")
    assert state.outcome == "partial" and state.last_attempt_at is not None and state.last_success_at is None


def test_comment_page_timeout_preserves_other_stream(ig, caplog):
    from providers.meta_comments import fetch_instagram_comments

    def fetch(_token, since):
        first = SimpleNamespace(
            json=lambda: {
                "data": [{"id": "one", "comments": {"data": [], "paging": {"next": "https://graph.example.com/next"}}}]
            }
        )
        return fetch_instagram_comments(
            Mock(side_effect=[first, httpx.ReadTimeout("sensitive-response")]),
            platform=ig.platform,
            host="https://graph.example.com",
            media_url="https://graph.example.com/media",
            access_token="",
            owner_id="owner",
            since=since,
        )

    sync(ig, Mock(return_value=[message("ok", "dm")]), fetch)
    state = ig.instagram_polls.get(channel="comment")
    assert state.outcome == "timeout" and state.last_success_at is None and state.failures == 1
    assert ig.instagram_polls.get(channel="dm").last_success_at
    assert "sensitive-response" not in caplog.text


def test_other_account_progress_cannot_hide_first_read(ig):
    sync(ig, Mock(return_value=[]), Mock(return_value=[]))
    other = SocialAccount.objects.create(
        workspace=ig.workspace,
        platform=ig.platform,
        account_platform_id="other",
        account_name="Other",
        connection_status="connected",
    )
    dm = Mock(return_value=[message("second", "dm")])
    comments = Mock(return_value=[])
    sync(other, dm, comments)
    assert dm.call_args.args[1] is comments.call_args.args[1] is None
    assert not InboxMessage.objects.filter(social_account=ig).exists()
    assert other.instagram_polls.count() == 2 and ig.instagram_polls.count() == 2


@pytest.mark.parametrize("broken", ["dm", "comment"])
@pytest.mark.parametrize("empty", [False, True])
def test_per_stream_import_progress_on_independent_failure(ig, broken, empty):
    other = "dm" if broken == "comment" else "comment"
    batches = {kind: [message(kind, kind)] for kind in ("dm", "comment")}
    if empty:
        batches[other] = []
    engine = InboxSyncEngine()
    normal = engine._upsert_message

    def import_one(account, msg, **kwargs):
        if msg.message_type == broken:
            raise RuntimeError("synthetic import failure")
        return normal(account, msg, **kwargs)

    with patch.object(engine, "_upsert_message", side_effect=import_one), pytest.raises(RuntimeError):
        sync(ig, Mock(return_value=batches["dm"]), Mock(return_value=batches["comment"]), engine=engine)
    stored = InboxMessage.objects.filter(social_account=ig)
    rows = {r.channel: r for r in ig.instagram_polls.all()}
    assert rows[broken].outcome == "import_failed" and rows[broken].failures == 1
    assert rows[broken].last_success_at is None
    assert rows[other].outcome == "success" and rows[other].last_success_at is not None
    assert rows[other].failures == 0
    assert set(stored.values_list("platform_message_id", flat=True)) == (set() if empty else {other})
    ig.refresh_from_db()
    assert sync(ig, Mock(return_value=batches["dm"]), Mock(return_value=batches["comment"])) == 1
    assert stored.count() == (1 if empty else 2)
    assert all(r.outcome == "success" for r in ig.instagram_polls.all())


@pytest.mark.parametrize("outcome", ["timeout", "partial"])
def test_first_history_resumption_does_not_alert_for_old_messages(ig, outcome):
    from providers.meta_messaging import InstagramMessageBatch

    begin = InstagramMessageBatch(
        [message("older-1", "dm", 280)], poll_state={"conversations": ["second"]}, outcome=outcome
    )
    assert sync(ig, Mock(return_value=begin), Mock(return_value=[])) == 0
    ig.refresh_from_db()
    assert ig.instagram_polls.get(channel="dm").last_success_at is None
    finish = InstagramMessageBatch([message("older-2", "dm", 260), message("recent", "dm", 2)], poll_state={})
    assert sync(ig, Mock(return_value=finish), Mock(return_value=[])) == 1
    assert sync(ig, Mock(return_value=finish), Mock(return_value=[])) == 0
    assert InboxMessage.objects.filter(social_account=ig).count() == 3
    assert ig.instagram_polls.get(channel="dm").last_success_at is not None


def test_only_successful_dm_import_saves_continuation(ig):
    from providers.meta_messaging import InstagramMessageBatch

    saved = {"conversations": ["untouched"]}
    ig.instagram_dm_poll_state = saved
    ig.save(update_fields=["instagram_dm_poll_state"])
    engine = InboxSyncEngine()
    normal = engine._upsert_message

    def broken_comment(account, msg, **kw):
        if msg.message_type == "comment":
            raise RuntimeError("fixture")
        return normal(account, msg, **kw)

    continuation = {"conversations": ["next"]}
    dm = InstagramMessageBatch([message("dm-item", "dm")], poll_state=continuation)
    with patch.object(engine, "_upsert_message", side_effect=broken_comment), pytest.raises(RuntimeError):
        sync(ig, Mock(return_value=dm), Mock(return_value=[message("comment-item", "comment")]), engine=engine)
    ig.refresh_from_db()
    assert ig.instagram_dm_poll_state == (continuation if ig.platform == "instagram" else saved)
    assert ig.instagram_polls.get(channel="comment").outcome == "import_failed"
    assert ig.instagram_polls.get(channel="dm").outcome == "partial"


@pytest.mark.parametrize("level", ["media", "replies"])
@pytest.mark.parametrize("kind", ["untrusted", "complete", "timeout"])
def test_comment_edges_only_advance_when_read_and_imported(ig, level, kind):
    from providers.meta_comments import fetch_instagram_comments

    origin = "https://graph.example.com"
    edge = "post/replies" if level == "replies" else "media"
    next_url = (origin if kind != "untrusted" else "https://other.example.com") + "/" + edge + "?after=two"
    first = {
        "id": "first",
        "text": "First",
        "timestamp": timezone.now().isoformat(),
        "from": {"id": "reader"},
        "replies": {"data": []},
    }
    root = {"data": [{"id": "post", "comments": {"data": [first]}}]}
    (root if level == "media" else first["replies"])["paging"] = {"next": next_url}
    second = {"id": "second", "text": "Second", "timestamp": timezone.now().isoformat(), "from": {"id": "reader"}}
    end = {"data": [second]} if level == "replies" else {"data": [{"id": "post2", "comments": {"data": [second]}}]}
    calls = []

    def read(_method, url, **kw):
        assert url.startswith(origin + "/")
        calls.append(url)
        if len(calls) == 1:
            return SimpleNamespace(json=lambda: root)
        assert len(calls) == 2 and url == next_url
        if kind == "timeout":
            raise httpx.ReadTimeout("fixture")
        return SimpleNamespace(json=lambda: end)

    def fetch(_access, since):
        return fetch_instagram_comments(
            read,
            platform=ig.platform,
            host=origin,
            media_url=origin + "/media",
            access_token="",
            owner_id="self",
            since=since,
        )

    sync(ig, Mock(return_value=[]), fetch)
    row = ig.instagram_polls.get(channel="comment")
    assert ig.instagram_polls.get(channel="dm").outcome == "success"
    assert row.outcome == {"complete": "success", "timeout": "timeout", "untrusted": "partial"}[kind]
    assert (row.last_success_at is not None) == (kind == "complete")
    assert len(calls) == (1 if kind == "untrusted" else 2)
    assert set(InboxMessage.objects.filter(social_account=ig).values_list("platform_message_id", flat=True)) == (
        {"first", "second"} if kind == "complete" else {"first"}
    )


@pytest.mark.parametrize("which", ["exception", "partial", "unavailable", "empty", "resume"])
def test_backfill_reports_incomplete_reads_without_exposing_payloads(ig, which, caplog):
    from io import StringIO

    from django.core.management import call_command
    from django.core.management.base import CommandError

    from providers.meta_messaging import InstagramMessageBatch

    original = {"conversations": ["routine-cursor"]}
    ig.instagram_dm_poll_state = original
    ig.save(update_fields=["instagram_dm_poll_state"])
    cursor = {"conversations": ["restore"]}
    marker = "synthetic-private-body"
    provider = SimpleNamespace(credentials={}, _fetch_media_comments=Mock(return_value=[]))

    def dm(_access, since):
        assert since is not None
        if which == "exception":
            raise RuntimeError(marker)
        if which == "resume":
            if not provider.credentials.get("instagram_dm_poll_state"):
                return InstagramMessageBatch([message("older1", "dm", 240)], poll_state=cursor)
            assert provider.credentials["instagram_dm_poll_state"] == cursor
            return InstagramMessageBatch([message("older2", "dm", 205)], poll_state={})
        return InstagramMessageBatch(outcome="success" if which == "empty" else which)

    provider._fetch_direct_messages = Mock(side_effect=dm)
    cls = InstagramProvider if ig.platform == "instagram" else InstagramLoginProvider
    provider.get_messages = cls.get_messages.__get__(provider, cls)
    output = StringIO()
    stderr = StringIO()
    with (
        patch("apps.inbox.management.commands.backfill_inbox.get_provider", return_value=provider),
        patch("apps.publisher.engine._resolve_publish_credentials", return_value={}),
        patch.object(InboxSyncEngine, "_notify_new_message") as notify,
    ):

        def run():
            call_command("backfill_inbox", "--account-id", str(ig.pk), stdout=output, stderr=stderr)

        if which in {"empty", "resume"}:
            run()
            assert "Backfill complete." in output.getvalue()
            assert not stderr.getvalue()
            assert InboxMessage.objects.filter(social_account=ig).count() == (2 if which == "resume" else 0)
        else:
            with pytest.raises(CommandError) as err:
                run()
            assert "Backfill complete." not in output.getvalue() and ": 0 messages" not in output.getvalue()
            assert marker not in str(err.value) and stderr.getvalue()
        notify.assert_not_called()
    assert marker not in output.getvalue() + stderr.getvalue() + caplog.text
    ig.refresh_from_db()
    assert ig.instagram_dm_poll_state == original and not ig.instagram_polls.exists()


@pytest.mark.parametrize("target", ["messages", "conversations"])
@pytest.mark.parametrize("incomplete", [False, True])
def test_login_walks_both_edges_with_a_bounded_read(target, incomplete):
    from providers.instagram_login import API_BASE

    def item(name):
        return {"id": name, "created_time": timezone.now().isoformat(), "message": "Text", "from": {"id": "buyer"}}

    def convo(name):
        return {"id": name, "messages": {"data": [item(name)]}}

    calls = []
    root = {"data": [convo("first")]}
    follow = API_BASE + ("/me/conversations" if target == "conversations" else "/first/messages") + "?after=next"
    edge = root if target == "conversations" else root["data"][0]["messages"]
    edge["paging"] = {"next": follow}

    def get(method, url, **kwargs):
        calls.append(url)
        if len(calls) == 1:
            return SimpleNamespace(json=lambda: root)
        assert url == follow and method == "GET"
        if incomplete:
            raise httpx.ReadTimeout("unlogged fixture")
        return SimpleNamespace(
            json=lambda: {"data": [convo("second") if target == "conversations" else item("second")]}
        )

    reader = SimpleNamespace(credentials={"ig_user_id": "own"}, _request=get)
    result = InstagramLoginProvider._fetch_direct_messages(reader, "", since=None)
    assert len(calls) == 2 and calls[0] == API_BASE + "/me/conversations"
    assert result.outcome == ("timeout" if incomplete else "success")
    assert [m.platform_message_id for m in result] == (["first"] if incomplete else ["first", "second"])


def test_login_truncated_reply_under_wrong_host_does_not_fetch():
    first = {
        "data": [{"id": "x", "messages": {"data": [], "paging": {"next": "https://outside.example.com/x/messages"}}}]
    }
    get = Mock(return_value=SimpleNamespace(json=lambda: first))
    reader = SimpleNamespace(credentials={"ig_user_id": "own"}, _request=get)
    result = InstagramLoginProvider._fetch_direct_messages(reader, "", since=None)
    assert result.outcome == "partial"
    get.assert_called_once()


def test_total_and_consecutive_failures_are_not_the_same_clock(ig):
    fail = Mock(side_effect=httpx.ReadTimeout("synthetic timeout"))
    clean = Mock(return_value=[])
    for _ in range(2):
        sync(ig, fail, clean)
    row = ig.instagram_polls.get(channel="dm")
    assert row.failures == 2 and row.last_success_at is None
    sync(ig, clean, clean)
    row.refresh_from_db()
    assert row.failures == 2 and row.last_success_at is not None
    assert row.consecutive_failures == 0
    sync(ig, fail, clean)
    row.refresh_from_db()
    assert row.failures == 3 and row.consecutive_failures == 1
    assert row.last_attempt_at > row.last_success_at
    assert ig.instagram_polls.get(channel="comment").consecutive_failures == 0
