"""Offline Instagram cursor, notification, and history contract tests."""

from datetime import timedelta
from io import StringIO
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from apps.inbox.models import InboxMessage, InboxSLAConfig
from apps.inbox.tasks import InboxSyncEngine
from apps.inbox.tests.test_instagram_poll_status import message
from apps.social_accounts.models import SocialAccount
from providers.exceptions import APIError
from providers.instagram import InstagramProvider
from providers.instagram_login import InstagramLoginProvider
from providers.meta_messaging import InstagramMessageBatch

pytestmark = pytest.mark.django_db


@pytest.fixture(params=["instagram", "instagram_login"])
def connection(inbox_workspace, request):
    return SocialAccount.objects.create(
        workspace=inbox_workspace,
        platform=request.param,
        account_name="Demo page",
        account_platform_id="own",
        connection_status="connected",
    )


def provider(account):
    factory = InstagramProvider if account.platform == "instagram" else InstagramLoginProvider
    return factory({"ig_user_id": "own", "page_id": "page", "account_handle": "owner"})


def response(data):
    return SimpleNamespace(json=lambda: data)


def sync_one(account, reader, *, engine=None, cycle=False):
    engine = engine or InboxSyncEngine()
    with (
        patch("apps.inbox.tasks.get_provider", return_value=reader),
        patch("apps.publisher.engine._resolve_publish_credentials", return_value={}),
        patch.object(engine, "_notify_new_message") as arrival,
        patch.object(engine, "_notify_sla_overdue") as overdue,
    ):
        if cycle:
            engine.run_cycle()
        else:
            engine._sync_account(account)
    account.refresh_from_db()
    return (
        [call.args[0].platform_message_id for call in arrival.call_args_list],
        [call.args[0].platform_message_id for call in overdue.call_args_list],
    )


def manual(account, reader, *, days=7, fails=False):
    out, err = StringIO(), StringIO()
    with (
        patch("apps.inbox.management.commands.backfill_inbox.get_provider", return_value=reader),
        patch("apps.publisher.engine._resolve_publish_credentials", return_value={}),
        patch.object(InboxSyncEngine, "_notify_new_message") as notice,
    ):

        def invoke():
            call_command("backfill_inbox", "--account-id", str(account.pk), "--days", str(days), stdout=out, stderr=err)

        if fails:
            with pytest.raises(CommandError):
                invoke()
            assert "Backfill complete." not in out.getvalue() and err.getvalue()
        else:
            invoke()
        notice.assert_not_called()
    return out.getvalue(), err.getvalue()


def comment(uid, minutes=0):
    return {
        "id": uid,
        "from": {"id": "reader"},
        "text": "Example",
        "timestamp": (timezone.now() - timedelta(minutes=minutes)).isoformat(),
    }


def media(items, key="post"):
    return {"id": key, "comments": {"data": items}}


def degrade(account):
    p = provider(account)
    p._fetch_direct_messages = Mock(return_value=[])
    p._request = Mock(
        side_effect=[
            APIError("synthetic rejected field", status_code=400),
            response({"data": [media([comment("top")])]}),
        ]
    )
    return p


def test_degraded_replies_never_complete_or_lose_top_level(connection):
    p = provider(connection)
    p._fetch_direct_messages = Mock(return_value=[])
    p._fetch_media_comments = Mock(return_value=[])
    sync_one(connection, p)
    watermark = connection.instagram_polls.get(channel="comment").last_success_at
    retry = degrade(connection)
    sync_one(connection, retry)
    assert "replies" not in retry._request.call_args.kwargs["params"]["fields"]
    assert InboxMessage.objects.filter(social_account=connection, platform_message_id="top").exists()
    row = connection.instagram_polls.get(channel="comment")
    assert row.outcome == "partial" and row.last_success_at == watermark and row.last_attempt_at > watermark
    assert connection.instagram_polls.get(channel="dm").outcome == "success"
    ready = provider(connection)
    ready._fetch_direct_messages = Mock(return_value=[])
    ready._request = Mock(
        return_value=response({"data": [media([{**comment("top"), "replies": {"data": [comment("child")]}}])]})
    )
    sync_one(connection, ready)
    assert set(
        InboxMessage.objects.filter(social_account=connection).values_list("platform_message_id", flat=True)
    ) == {"top", "child"}
    row.refresh_from_db()
    assert row.outcome == "success" and row.last_success_at > watermark


def test_manual_does_not_certify_missing_replies(connection):
    manual(connection, degrade(connection), fails=True)
    assert InboxMessage.objects.filter(social_account=connection, platform_message_id="top").exists()
    assert not connection.instagram_polls.exists()


@pytest.mark.parametrize("edge", ["comment", "dm"])
@pytest.mark.parametrize("reason", ["timeout", "partial"])
def test_empty_success_then_incomplete_first_nonempty_cycle(connection, edge, reason):
    InboxSLAConfig.objects.create(workspace=connection.workspace, is_active=True, target_response_minutes=20)

    def cycle(result):
        p = provider(connection)
        p._fetch_media_comments = Mock(return_value=result if edge == "comment" else [])
        p._fetch_direct_messages = Mock(return_value=result if edge == "dm" else [])
        return sync_one(connection, p, cycle=True)

    assert cycle([]) == ([], [])
    before = connection.instagram_polls.get(channel=edge).last_success_at
    assert before
    first = InstagramMessageBatch([message("history-a", edge, 400)], outcome=reason)
    assert cycle(first) == ([], [])
    assert connection.instagram_polls.get(channel=edge).last_success_at == before
    second = [message("history-b", edge, 300), message("new", edge, 2)]
    assert cycle(second) == (["new"], [])
    assert cycle(second) == ([], [])
    live = InboxMessage.objects.get(social_account=connection, platform_message_id="new")
    InboxMessage.objects.filter(pk=live.pk).update(received_at=timezone.now() - timedelta(minutes=25))
    assert cycle([]) == ([], ["new"])
    assert cycle([]) == ([], [])
    assert InboxMessage.objects.filter(social_account=connection).count() == 3


def test_prior_empty_read_is_not_a_completed_first_import(connection):
    def read(batch):
        p = provider(connection)
        p._fetch_direct_messages = Mock(return_value=batch)
        p._fetch_media_comments = Mock(return_value=[])
        return sync_one(connection, p)[0]

    assert read([]) == []
    assert read(InstagramMessageBatch([message("old-1", "dm", 140)], outcome="timeout")) == []
    assert read([message("old-2", "dm", 180), message("current", "dm", 1)]) == ["current"]


def sample_dm(key, minutes=0):
    return {
        "id": key,
        "from": {"id": "reader"},
        "message": "Example",
        "created_time": (timezone.now() - timedelta(minutes=minutes)).isoformat(),
    }


def walk_reader(account, edge, calls, *, stop=False, leak_probe=False, comment_created_at=None):
    from urllib.parse import parse_qs, urlsplit

    from providers.instagram import BASE_URL
    from providers.instagram_login import API_BASE

    base = BASE_URL if account.platform == "instagram" else API_BASE
    p = provider(account)
    if edge in ("messages", "conversations"):
        p._fetch_media_comments = Mock(return_value=[])
    else:
        p._fetch_direct_messages = Mock(return_value=[])
    resource = {
        "media": "own" if account.platform == "instagram" else "me",
        "comments": "post",
        "replies": "parent",
        "messages": "thread",
        "conversations": "me",
    }[edge]

    def page(method, url, **kw):
        query = parse_qs(urlsplit(url).query)
        step = int(query.get("after", [(kw.get("params") or {}).get("after", 1)])[0])
        assert method == "GET" and url.startswith(base + "/")
        calls.append((step, url))
        if stop and step == 5:
            raise TimeoutError("synthetic unavailable page")
        more = {}
        if step < 5:
            after = str(step + 1)
            path = f"{base}/{resource}/{edge}?after={after}"
            if leak_probe:
                path += "&access_token=fixture-never-forward&appsecret_proof=fixture-never-forward"
            more = {"paging": {"next": path, "cursors": {"after": after}}}
        key = f"{edge}-{step}"
        if edge == "messages":
            items = [sample_dm(key)]
        elif edge == "conversations":
            items = [{"id": "t" + str(step), "messages": {"data": [sample_dm(key)]}}]
        elif edge == "media":
            items = [media([comment(key)], "p" + str(step))]
        else:
            items = [comment(key)]
            if comment_created_at is not None:
                items[0]["timestamp"] = comment_created_at.isoformat()
        leaf = {"data": items, **more}
        if step == 1:
            if edge == "comments":
                leaf = {"data": [{"id": "post", "comments": leaf}]}
            elif edge == "replies":
                leaf = {"data": [media([{**comment("parent"), "replies": leaf}])]}
            elif edge == "messages":
                leaf = {"data": [{"id": "thread", "messages": leaf}]}
        return response(leaf)

    p._request = Mock(side_effect=page)
    return p


@pytest.mark.parametrize("edge", ["media", "comments", "replies", "direct"])
@pytest.mark.parametrize("stop", [False, True])
def test_resume_fifth_page_after_new_provider(connection, edge, stop):
    import json

    if edge == "direct":
        connection.platform = "instagram_login"
        connection.save(update_fields=["platform"])
        edge = "messages" if stop else "conversations"
    channel = "dm" if edge in ("messages", "conversations") else "comment"
    calls = []
    sync_one(connection, walk_reader(connection, edge, calls, leak_probe=True))
    row = connection.instagram_polls.get(channel=channel)
    assert row.outcome == "partial" and not row.last_success_at
    assert [n for n, _ in calls] == [1, 2, 3, 4]
    started = row.last_attempt_at
    again = SocialAccount.objects.get(pk=connection.pk)
    sync_one(again, walk_reader(again, edge, calls, stop=stop))
    assert [n for n, _ in calls] == [1, 2, 3, 4, 5]
    assert all("fixture-never-forward" not in url for _, url in calls)
    if stop:
        row.refresh_from_db()
        assert row.outcome == "timeout" and row.last_success_at is None
        assert "fixture-never-forward" not in json.dumps(row.continuation)
        assert "https://" not in json.dumps(row.continuation)
        sync_one(again, walk_reader(again, edge, calls))
        assert [n for n, _ in calls] == [1, 2, 3, 4, 5, 5]
    row.refresh_from_db()
    assert row.outcome == "success" and row.last_success_at == started and not row.continuation
    expected = {f"{edge}-{n}" for n in range(1, 6)}
    if edge == "replies":
        expected.add("parent")
    got = InboxMessage.objects.filter(social_account=connection)
    assert set(got.values_list("platform_message_id", flat=True)) == expected and got.count() == len(expected)
    last = got.get(platform_message_id=edge + "-5")
    if edge == "replies":
        assert last.extra["parent_id"] == "parent" and last.extra["post_id"] == "post"
    if edge == "messages":
        assert last.extra["conversation_id"] == "thread"


def test_follow_up_query_does_not_forward_response_credentials(connection):
    calls = []
    sync_one(connection, walk_reader(connection, "comments", calls, leak_probe=True))
    assert len(calls) == 4 and all("fixture-never-forward" not in url for _, url in calls)


def test_manual_history_follows_comment_cursor_without_changing_routine(connection):
    calls = []
    sync_one(connection, walk_reader(connection, "comments", calls))
    prior = list(connection.instagram_polls.order_by("pk").values())
    manual_calls = []
    # These are historical pages, not messages created at fetch time.
    ready = timezone.now() - timedelta(minutes=10)
    out, err = manual(connection, walk_reader(connection, "comments", manual_calls, comment_created_at=ready))
    assert [n for n, _ in manual_calls] == [1, 2, 3, 4, 5] and "Backfill complete." in out and not err
    assert list(connection.instagram_polls.order_by("pk").values()) == prior
    assert InboxMessage.objects.filter(social_account=connection).count() == 5


@pytest.mark.parametrize("days", [2, 60])
def test_manual_dates_are_strict_for_both_channels(connection, days):
    p = provider(connection)
    cutoff = days * 24 * 60
    p._fetch_direct_messages = Mock(
        return_value=[message("inside", "dm", cutoff - 5), message("outside", "dm", cutoff + 5)]
    )
    p._request = Mock(
        return_value=response(
            {"data": [media([comment("in-comment", cutoff - 5), comment("out-comment", cutoff + 5)])]}
        )
    )
    out, err = manual(connection, p, days=days)
    assert not err and "2 messages" in out
    assert set(
        InboxMessage.objects.filter(social_account=connection).values_list("platform_message_id", flat=True)
    ) == {"in-comment", "inside"}
    assert "since" not in p._request.call_args.kwargs["params"]
    assert not connection.instagram_polls.exists()
    InboxSLAConfig.objects.create(workspace=connection.workspace, is_active=True, target_response_minutes=5)
    with patch.object(InboxSyncEngine, "_notify_sla_overdue") as sla:
        InboxSyncEngine().check_sla()
        sla.assert_not_called()


def test_other_platform_preserves_nonfatal_backfill_error(inbox_workspace):
    account = SocialAccount.objects.create(
        workspace=inbox_workspace,
        platform="facebook",
        account_name="Demo",
        account_platform_id="other",
        connection_status="connected",
    )
    p = SimpleNamespace(get_messages=Mock(side_effect=RuntimeError("fixture-sensitive-response")))
    out, err = manual(account, p)
    assert "fixture-sensitive-response" not in out + err and "RuntimeError" in err
    assert "Backfill complete." not in out


def test_import_failure_at_page_five_does_not_discard_checkpoint(connection):
    calls = []
    sync_one(connection, walk_reader(connection, "replies", calls))
    row = connection.instagram_polls.get(channel="comment")
    checkpoint = row.continuation
    assert checkpoint and len(checkpoint["edges"]) == 1
    engine = InboxSyncEngine()
    with (
        patch.object(engine, "_upsert_message", side_effect=RuntimeError("offline write failure")),
        pytest.raises(RuntimeError, match="offline write failure"),
    ):
        sync_one(connection, walk_reader(connection, "replies", calls), engine=engine)
    row.refresh_from_db()
    assert row.continuation == checkpoint and row.outcome == "import_failed" and not row.last_success_at
    assert not InboxMessage.objects.filter(social_account=connection, platform_message_id="replies-5").exists()
    sync_one(connection, walk_reader(connection, "replies", calls))
    assert [n for n, _ in calls] == [1, 2, 3, 4, 5, 5]
    row.refresh_from_db()
    assert row.outcome == "success" and not row.continuation and row.history_complete and row.failures == 1
    assert InboxMessage.objects.filter(social_account=connection, platform_message_id="replies-5").count() == 1


def test_two_nested_chains_resume_with_distinct_parents(connection):
    from urllib.parse import parse_qs, urlsplit

    from providers.instagram import BASE_URL
    from providers.instagram_login import API_BASE

    base = BASE_URL if connection.platform == "instagram" else API_BASE

    def replies(key, n):
        data = {"data": [comment(f"{key}-{n}")]}
        if n < 5:
            data["paging"] = {"next": f"{base}/{key}/replies?after={n + 1}"}
        return data

    visits = []

    def get(method, url, **kw):
        if url.endswith("/media"):
            visits.append("root")
            return response({"data": [media([{**comment(key), "replies": replies(key, 1)} for key in ["one", "two"]])]})
        parts = urlsplit(url)
        key = parts.path.split("/")[-2]
        index = int(parse_qs(parts.query)["after"][0])
        visits.append((key, index))
        return response(replies(key, index))

    for _ in range(2):
        p = provider(connection)
        p._request = Mock(side_effect=get)
        p._fetch_direct_messages = Mock(return_value=[])
        sync_one(connection, p)
    assert visits.count("root") == 1 and visits[-2:] == [("one", 5), ("two", 5)]
    rows = InboxMessage.objects.filter(social_account=connection)
    assert rows.count() == 12
    for key in ["one", "two"]:
        assert rows.get(platform_message_id=key + "-5").extra["parent_id"] == key
    assert connection.instagram_polls.get(channel="comment").outcome == "success"


def test_real_messaging_parsers_do_not_exceed_manual_dates(connection):
    p = provider(connection)
    p._fetch_media_comments = Mock(return_value=[])
    rows = [sample_dm("recent", 10), sample_dm("before-window", 3600)]

    def get(method, url, **kw):
        if url.endswith("/conversations"):
            return response({"data": [{"id": "thread", "messages": {"data": rows}}]})
        assert url.endswith("/thread/messages")
        return response({"data": rows})

    p._request = Mock(side_effect=get)
    out, err = manual(connection, p, days=1)
    assert "1 messages" in out and not err
    assert list(
        InboxMessage.objects.filter(social_account=connection).values_list("platform_message_id", flat=True)
    ) == ["recent"]
    assert not connection.instagram_polls.exists()


def test_failure_does_not_silence_sla_on_existing_live_message(connection):
    InboxSLAConfig.objects.create(workspace=connection.workspace, is_active=True, target_response_minutes=5)
    engine = InboxSyncEngine()
    item = message("live", "dm", 20)
    with patch.object(engine, "_notify_new_message") as notice:
        engine._upsert_message(connection, item)
        notice.assert_called_once()
    p = provider(connection)
    p._fetch_direct_messages = Mock(return_value=[item])
    p._fetch_media_comments = Mock(return_value=[])
    manual(connection, p)
    with patch.object(engine, "_notify_sla_overdue") as sla:
        engine.check_sla()
        assert [c.args[0].platform_message_id for c in sla.call_args_list] == ["live"]
