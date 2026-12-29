"""Exercise Threads inbox against synthetic responses only."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from apps.inbox.models import InboxMessage, InboxSLAConfig
from apps.inbox.tasks import InboxSyncEngine
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace
from providers.threads import ThreadsProvider


@pytest.fixture
def account(db, organization):
    workspace = Workspace.objects.create(name="Threads test", organization=organization)
    item = SocialAccount.objects.create(
        workspace=workspace,
        platform="threads",
        account_platform_id="1001",
        account_name="Desk",
        account_handle="desk",
        connection_status="connected",
    )
    item.oauth_access_token = "synthetic"
    item.save()
    return item


def root(key="2001"):
    return {
        "id": key,
        "owner": {"id": "1001"},
        "username": "desk",
        "has_replies": True,
        "permalink": "https://www.threads.com/@desk/post/old",
    }


def row(key="3001", *, mine=False, days=14, parent="2001", post="2001"):
    return {
        "id": key,
        "text": "hello",
        "is_reply": True,
        "is_reply_owned_by_me": mine,
        "username": "desk" if mine else "reader",
        "replied_to": {"id": parent},
        "root_post": {"id": post},
        "timestamp": (timezone.now() - timedelta(days=days)).isoformat(),
        "hide_status": "NOT_HUSHED",
    }


@pytest.fixture
def graph(monkeypatch):
    data = {
        "me": {"id": "1001", "username": "desk"},
        "me/threads": {"data": [root()]},
        "2001/conversation": {"data": [row(), row("3002", mine=True)]},
    }

    def request(self, method, url, **kwargs):
        import httpx

        assert method == "GET" and url.startswith("https://graph.threads.com/v1.0/")
        path = url.split("/v1.0/")[1]
        page = data[path]
        if callable(page):
            page = page(kwargs.get("params", {}))
        return httpx.Response(200, json=page)

    monkeypatch.setattr(ThreadsProvider, "_request", request)
    return data


def test_old_post_without_studio_record_then_new_nested_reply(account, graph):
    engine = InboxSyncEngine()
    InboxSLAConfig.objects.create(workspace=account.workspace, is_active=True, target_response_minutes=5)
    with patch.object(engine, "_notify_new_message") as new, patch.object(engine, "_notify_sla_overdue") as overdue:
        engine.sync_all()
        assert InboxMessage.objects.count() == 1
        old = InboxMessage.objects.get()
        assert (
            old.platform_message_id == "3001" and old.social_account == account and old.workspace == account.workspace
        )
        assert old.extra["post_id"] == "2001" and old.extra["parent_id"] == "2001" and old.related_post_id is None
        assert old.sender_handle == "reader" and old.body == "hello"
        engine.check_sla()
        overdue.assert_not_called()
        new.assert_not_called()
        graph["2001/conversation"]["data"].extend(
            [row("3003", days=0, parent="3001"), row("3003", days=0, parent="3001")]
        )
        engine.sync_all()
        engine.sync_all()
        assert InboxMessage.objects.count() == 2
        child = InboxMessage.objects.get(platform_message_id="3003")
        assert child.extra["parent_id"] == "3001" and child.parent_message_id == old.pk
        new.assert_called_once_with(child)


def page(rows, after=None):
    return {
        "data": rows,
        "paging": {"cursors": {"after": after}, "next": "https://invalid.test/untrusted?token=no"} if after else {},
    }


def test_resume_two_edges_across_restart(account, graph, monkeypatch):
    from providers import threads_inbox

    monkeypatch.setattr(threads_inbox, "PAGE_BUDGET", 2, raising=False)
    graph["me/threads"] = lambda p: page([root("2002")]) if p.get("after") == "roots" else page([root()], "roots")
    graph["2001/conversation"] = lambda p: (
        page([row("3001")]) if p.get("after") == "more" else page([row("3003", parent="3001")], "more")
    )
    graph["2002/conversation"] = page([row("3004", post="2002", parent="2002", days=0)])
    with patch.object(InboxSyncEngine, "_notify_new_message") as new:
        InboxSyncEngine().sync_all()
        account.refresh_from_db()
        assert account.inbox_initial_backfill_cursor and "invalid.test" not in account.inbox_initial_backfill_cursor
        assert account.inbox_last_deep_sweep_at is None
        InboxSyncEngine().sync_all()
        InboxSyncEngine().sync_all()
        account.refresh_from_db()
        assert not account.inbox_initial_backfill_cursor and account.inbox_last_deep_sweep_at
        assert InboxMessage.objects.count() == 3
        assert InboxMessage.objects.get(platform_message_id="3003").parent_message.platform_message_id == "3001"
        new.assert_called_once_with(InboxMessage.objects.get(platform_message_id="3004"))


def test_manual_history_pages_do_not_touch_poll_or_live(account, graph):
    from django.core.management import call_command

    graph["2001/conversation"] = lambda p: (
        page([row("3004", days=20), row("3005", days=-1)])
        if p.get("after") == "next"
        else page([row(), row("3006", days=60)], "next")
    )
    with patch.object(InboxSyncEngine, "_notify_new_message") as new:
        call_command("backfill_inbox", platform="threads", days=30)
        new.assert_not_called()
    account.refresh_from_db()
    assert account.inbox_last_polled_at is None and not account.inbox_initial_backfill_cursor
    assert set(InboxMessage.objects.values_list("platform_message_id", flat=True)) == {"3001", "3004"}


@pytest.mark.parametrize(
    "fault", ["rebound", "wrong_root", "wrong_owner", "loop", "no_cursor", "no_owner_flag", "failed_write"]
)
def test_sync_rejects_invalid_or_incomplete_reads(account, graph, fault, monkeypatch):
    engine = InboxSyncEngine()
    if fault == "rebound":

        def rotate(p):
            account.oauth_access_token = "replacement"
            account.save()
            return page([row()])

        graph["2001/conversation"] = rotate
    if fault == "wrong_root":
        graph["2001/conversation"] = page([row(post="4444")])
    if fault == "wrong_owner":
        graph["me"]["id"] = "1002"
    if fault == "loop":
        graph["2001/conversation"] = page([row()], "cycle")
    if fault == "no_cursor":
        graph["2001/conversation"] = {"data": [row()], "paging": {"next": "https://invalid.test"}}
    if fault == "no_owner_flag":
        del graph["2001/conversation"]["data"][0]["is_reply_owned_by_me"]
    if fault == "failed_write":
        monkeypatch.setattr(engine, "_upsert_message", lambda *a, **kw: 1 / 0)
    engine.sync_all()
    account.refresh_from_db()
    assert not InboxMessage.objects.exists() and not account.inbox_last_deep_sweep_at


def test_no_history_alerts_after_a_live_reply(account, graph):
    old = row()
    graph["2001/conversation"] = page([row("3003", days=0)])
    with patch.object(InboxSyncEngine, "_notify_new_message") as notify:
        InboxSyncEngine().sync_all()
        graph["2001/conversation"] = page([old])
        InboxSyncEngine().sync_all()
        assert InboxMessage.objects.count() == 2 and notify.call_count == 1


@pytest.fixture
def target(account, graph):
    InboxSyncEngine().sync_all()
    return InboxMessage.objects.get()


@pytest.fixture
def sent_wire(monkeypatch, target):
    import httpx

    calls = []
    data = {
        "me": {"id": "1001", "username": "desk"},
        "2001": root(),
        "3001": row(),
        "1001/threads": {"id": "4001"},
        "4001": {"status": "FINISHED"},
        "1001/threads_publish": {"id": "5001"},
        "5001": row("5001", mine=True, parent="3001") | {"text": "Thanks!"},
    }

    def request(self, method, url, **kwargs):
        assert url.startswith("https://graph.threads.com/v1.0/") and kwargs["access_token"] == "synthetic"
        path = url.split("/v1.0/")[1]
        if method == "POST":
            calls.append((path, kwargs["data"]))
        obj = data[path]
        if isinstance(obj, Exception):
            raise obj
        return httpx.Response(200, json=obj)

    monkeypatch.setattr(ThreadsProvider, "_request", request)
    return calls, data


def test_only_published_reply_not_container_is_sent(target, sent_wire):
    from apps.inbox import services

    calls, _ = sent_wire
    reply = services.send_reply(message=target, body="Thanks!")
    assert calls == [
        (
            "1001/threads",
            {"media_type": "TEXT", "text": "Thanks!", "auto_publish_text": "false", "reply_to_id": "3001"},
        ),
        ("1001/threads_publish", {"creation_id": "4001"}),
    ]
    reply.refresh_from_db()
    assert reply.platform_reply_id == "5001" and reply.status == "sent" and reply.sent_at
    with pytest.raises(services.ReplyStateError):
        services.send_reply_now(reply)
    assert len(calls) == 2


@pytest.mark.parametrize(
    "fault",
    [
        "mine",
        "other_thread",
        "wrong_account",
        "hidden",
        "oversize",
        "wrong_workspace",
        "disconnect",
        "missing_scope",
        "no_method",
        "missing_container",
        "not_ready",
        "sent_elsewhere",
    ],
)
def test_preflight_and_creation_fail_closed(target, sent_wire, fault, monkeypatch):
    from apps.inbox import services
    from providers.exceptions import MessagingError

    calls, data = sent_wire
    if fault == "mine":
        data["3001"]["is_reply_owned_by_me"] = True
    if fault == "other_thread":
        data["3001"]["root_post"] = {"id": "9999"}
    if fault == "wrong_account":
        data["me"]["id"] = "1002"
    if fault == "hidden":
        data["3001"]["hide_status"] = "HUSHED"
    if fault == "sent_elsewhere":
        data["2001"]["owner"] = {"id": "1002"}
    if fault == "wrong_workspace":
        target.workspace = Workspace.objects.create(name="Not here", organization=target.workspace.organization)
        target.save()
    if fault == "disconnect":
        target.social_account.connection_status = "error"
        target.social_account.save()
    if fault == "missing_scope":
        target.social_account.missing_scopes = ["threads_content_publish"]
        target.social_account.save()
    if fault == "no_method":
        monkeypatch.setattr(
            ThreadsProvider, "reply_to_comment", lambda *a, **kw: (_ for _ in ()).throw(NotImplementedError())
        )
    if fault == "missing_container":
        data["1001/threads"] = {}
    if fault == "not_ready":
        data["4001"] = {"status": "ERROR"}
    draft = services.create_reply_draft(message=target, body="x" * 501 if fault == "oversize" else "Thanks!")
    with pytest.raises((MessagingError, services.ReplyStateError)):
        services.send_reply_now(draft)
    draft.refresh_from_db()
    assert not draft.sent_at and not draft.platform_reply_id and draft.status != "sent"
    assert not any(path.endswith("threads_publish") for path, _ in calls)
    assert len(calls) == int(fault in ("missing_container", "not_ready"))


@pytest.mark.parametrize("failure", ["timeout", "empty", "same_id", "wrong_parent", "other_author", "wrong_body"])
def test_ambiguous_send_cannot_be_replayed(target, sent_wire, failure):
    from apps.inbox import services
    from providers.exceptions import MessagingError

    calls, data = sent_wire
    if failure == "timeout":
        data["1001/threads_publish"] = TimeoutError("not public diagnostics")
    if failure == "empty":
        data["1001/threads_publish"] = {}
    if failure == "same_id":
        data["1001/threads_publish"] = {"id": "4001"}
    if failure == "wrong_parent":
        data["5001"]["replied_to"] = {"id": "2001"}
    if failure == "other_author":
        data["5001"]["is_reply_owned_by_me"] = False
    if failure == "wrong_body":
        data["5001"]["text"] = "different"
    with pytest.raises(MessagingError):
        services.send_reply(message=target, body="Thanks!")
    reply = target.replies.get()
    assert reply.status == "unknown" and reply.sent_at is None and not reply.platform_reply_id
    assert "diagnostics" not in reply.send_error
    with pytest.raises(services.ReplyStateError):
        services.send_reply_now(reply)
    with pytest.raises(services.ReplyStateError):
        services.send_reply(message=target, body="Thanks!")
    assert len(calls) == 2


@pytest.mark.parametrize("lang", ["en", "zh"])
def test_public_reply_detail_and_uncertain_state(client, target, org_owner, sent_wire, lang):
    from django.urls import reverse

    from apps.members.models import WorkspaceMembership

    WorkspaceMembership.objects.create(workspace=target.workspace, user=org_owner, workspace_role="owner")
    client.force_login(org_owner)
    client.cookies["ui_lang"] = lang
    detail = reverse("inbox:message_detail", args=[target.workspace_id, target.pk])
    send = reverse("inbox:send_reply", args=[target.workspace_id, target.pk])
    content = client.get(detail, HTTP_HX_REQUEST="true").content.decode()
    assert "https://www.threads.com/@desk/post/old" in content
    assert ("公开回复" if lang == "zh" else "Public reply") in content
    sent_wire[1]["1001/threads_publish"] = TimeoutError()
    label = "发送结果待确认" if lang == "zh" else "Delivery unconfirmed"
    result = client.post(send, {"body": "Thanks!"})
    assert result.headers.get("HX-Reply-Failed") == "1" and label in result.content.decode()
    panel = client.get(detail, HTTP_HX_REQUEST="true").content.decode()
    assert label in panel and "Nothing was sent" not in panel
    if lang == "zh":
        assert "Delivery unconfirmed" not in panel and " ago" not in panel
    assert str(target.replies.get().pk) + "/send/" not in panel and "Retry send" not in panel
    assert client.post(send, {"body": "Thanks!"}).headers.get("HX-Reply-Failed") == "1"
    assert len(sent_wire[0]) == 2


def test_manual_draft_published_once(client, target, org_owner, sent_wire):
    from django.urls import reverse

    from apps.members.models import WorkspaceMembership

    WorkspaceMembership.objects.create(workspace=target.workspace, user=org_owner, workspace_role="owner")
    client.force_login(org_owner)
    link = reverse("inbox:save_reply_draft", args=[target.workspace_id, target.pk])
    assert client.post(link, {"body": "Thanks!"}).status_code == 200
    draft = target.replies.get()
    assert draft.status == "draft" and not sent_wire[0]
    url = reverse("inbox:send_reply_draft", args=[target.workspace_id, draft.pk])
    result = client.post(url)
    assert result.status_code == 200 and not result.headers.get("HX-Reply-Failed")
    assert client.post(url).status_code == 409
    draft.refresh_from_db()
    assert draft.status == "sent" and len(sent_wire[0]) == 2


def test_explicit_refusal_retains_failed_draft(target, sent_wire):
    from apps.inbox import services
    from providers.exceptions import APIError, MessagingError

    sent_wire[1]["1001/threads_publish"] = APIError("private diagnostics", status_code=403)
    with pytest.raises(MessagingError):
        services.send_reply(message=target, body="Thanks!")
    draft = target.replies.get()
    assert draft.status == "failed" and "diagnostics" not in draft.send_error and not draft.sent_at


def test_no_hidden_history_alert_on_consent_boundary(account, graph):
    graph["2001/conversation"] = page(
        [row(days=0) | {"timestamp": (account.connected_at - timedelta(minutes=2)).isoformat()}]
    )
    with patch.object(InboxSyncEngine, "_notify_new_message") as notify:
        InboxSyncEngine().sync_all()
        notify.assert_not_called()
        assert InboxMessage.objects.get().extra["threads_history"]


def test_real_wire_serialization_and_readback(target, monkeypatch):
    from urllib.parse import parse_qs

    import httpx

    from apps.inbox import services
    from providers.base import SocialProvider

    monkeypatch.setattr(ThreadsProvider, "_request", SocialProvider._request)
    calls = []

    def intercept(self, request, **kwargs):
        assert request.url.host == "graph.threads.com" and request.headers["authorization"] == "Bearer synthetic"
        path = request.url.path.removeprefix("/v1.0/")
        calls.append((request.method, path))
        data = {
            "me": {"id": "1001", "username": "desk"},
            "2001": root(),
            "3001": row(),
            "1001/threads": {"id": "4001"},
            "4001": {"status": "FINISHED"},
            "1001/threads_publish": {"id": "5001"},
            "5001": row("5001", mine=True, parent="3001") | {"text": "Thanks!"},
        }
        if request.method == "POST":
            body = parse_qs(request.content.decode())
            assert not request.url.query
            if path.endswith("threads"):
                assert body["reply_to_id"] == ["3001"] and body["auto_publish_text"] == ["false"]
            else:
                assert body == {"creation_id": ["4001"]}
        return httpx.Response(200, json=data[path])

    monkeypatch.setattr(httpx.Client, "send", intercept)
    sent = services.send_reply(message=target, body="Thanks!")
    assert sent.platform_reply_id == "5001" and calls[-1] == ("GET", "5001") and sum(m == "POST" for m, p in calls) == 2


@pytest.mark.parametrize("surface", ["rest", "mcp"])
@pytest.mark.parametrize("outcome", ["unknown", "denied", "sent"])
def test_programmatic_surfaces(target, org_owner, sent_wire, surface, outcome):
    from apps.api_keys.services import issue_api_key
    from apps.mcp.tests.test_inbox_tools import _call, _SecureClient
    from apps.members.models import PERMISSION_KEYS, WorkspaceMembership

    WorkspaceMembership.objects.create(user=org_owner, workspace=target.workspace, workspace_role="owner")
    key = issue_api_key(
        workspace=target.workspace,
        social_accounts=[target.social_account],
        issued_by=org_owner,
        name="isolated",
        permissions=["use_inbox"] if outcome == "denied" else list(PERMISSION_KEYS),
    )
    api = _SecureClient(HTTP_AUTHORIZATION=f"Bearer {key.plaintext_token}")
    if outcome == "unknown":
        sent_wire[1]["1001/threads_publish"] = {}
    if surface == "rest":
        response = api.post(
            f"/api/v1/inbox/{target.pk}/replies",
            data={"body": "Thanks!", "send": True},
            content_type="application/json",
        )
        text = response.content.decode()
        assert response.status_code == {"denied": 403, "unknown": 502, "sent": 201}[outcome]
    else:
        _, body = _call(api, "send_reply", {"message_id": str(target.pk), "body": "Thanks!"})
        text = str(body)
        assert ("result" in body) == (outcome == "sent")
    if outcome == "denied":
        assert not sent_wire[0] and not target.replies.exists()
    else:
        assert target.replies.get().status == outcome and len(sent_wire[0]) == 2
        if outcome == "unknown":
            assert "Delivery unconfirmed" in text and "Reply not sent" not in text


def test_resumable_failure_keeps_last_success_and_restores(account, graph, monkeypatch):
    from providers import threads_inbox

    monkeypatch.setattr(threads_inbox, "PAGE_BUDGET", 2)
    history = graph["2001/conversation"]
    graph["2001/conversation"] = page([row()], "old")
    engine = InboxSyncEngine()
    engine.sync_all()
    account.refresh_from_db()
    token = account.inbox_initial_backfill_cursor
    assert token
    graph["2001/conversation"] = lambda p: (_ for _ in ()).throw(TimeoutError())
    engine.sync_all()
    account.refresh_from_db()
    assert account.inbox_initial_backfill_cursor == token and not account.inbox_last_deep_sweep_at
    graph["2001/conversation"] = history
    engine.sync_all()
    account.refresh_from_db()
    assert (
        not account.inbox_initial_backfill_cursor
        and account.inbox_last_deep_sweep_at
        and InboxMessage.objects.count() == 1
    )


def test_cross_account_root_never_linked(target, account, graph):
    from apps.composer.models import PlatformPost, Post

    other = SocialAccount.objects.create(
        workspace=account.workspace, platform="threads", account_platform_id="1002", account_name="Other"
    )
    post = Post.objects.create(workspace=account.workspace, caption="synthetic")
    PlatformPost.objects.create(post=post, social_account=other, platform_post_id="2001", status="published")
    engine = InboxSyncEngine()
    account.refresh_from_db()
    engine._sync_account(account)
    target.refresh_from_db()
    assert not target.related_post_id
    correct = PlatformPost.objects.create(
        post=post, social_account=account, platform_post_id="2001", status="published"
    )
    account.refresh_from_db()
    engine._sync_account(account)
    target.refresh_from_db()
    assert target.related_post_id == correct.pk


def test_expired_connection_refused_before_transport(target, sent_wire):
    from apps.inbox import services

    target.social_account.token_expires_at = timezone.now() - timedelta(hours=1)
    target.social_account.save()
    with pytest.raises(services.ReplyStateError):
        services.send_reply(message=target, body="Thanks!")
    assert not sent_wire[0]


def test_repeated_sweep_does_not_move_existing_message(account, graph):
    engine = InboxSyncEngine()
    engine.sync_all()
    msg = InboxMessage.objects.get()
    graph["me/threads"] = page([root("2002")])
    graph["2002/conversation"] = page([row(post="2002", parent="2002")])
    engine.sync_all()
    msg.refresh_from_db()
    assert msg.extra["post_id"] == "2001" and msg.extra["parent_id"] == "2001"


def test_parent_mapping_requires_same_workspace(account, graph):
    from apps.composer.models import PlatformPost, Post

    other = Workspace.objects.create(name="Wrong", organization=account.workspace.organization)
    post = Post.objects.create(workspace=other, caption="private")
    PlatformPost.objects.create(post=post, social_account=account, platform_post_id="2001", status="published")
    InboxSyncEngine().sync_all()
    assert InboxMessage.objects.get().related_post_id is None


def test_expired_cursor_does_not_block_future_replies(account, graph):
    import json

    from providers.exceptions import APIError

    account.inbox_initial_backfill_cursor = json.dumps(
        {"owner": "1001", "pending": [], "posts": "expired", "comments": ""}
    )
    account.save()
    initial = graph["me/threads"]

    def get(p):
        if p.get("after"):
            raise APIError("expired cursor", status_code=400, raw_response={"error": {"code": 100}})
        return initial

    graph["me/threads"] = get
    engine = InboxSyncEngine()
    engine.sync_all()
    account.refresh_from_db()
    assert not account.inbox_last_deep_sweep_at
    engine.sync_all()
    assert InboxMessage.objects.count() == 1


def test_received_platform_reply_status_and_timestamp_on_both_pages(account, graph):
    graph["2001/conversation"] = page([row("3002", mine=True, parent="3001"), row()])
    InboxSyncEngine().sync_all()
    item = InboxMessage.objects.get()
    assert item.extra["threads_answered"] is True and not item.replies.exists()
    assert item.status != "unread" and item.extra["threads_history"] is True


def test_reject_mismatched_new_receipt_id(target, sent_wire):
    from apps.inbox import services
    from providers.exceptions import MessagingError

    sent_wire[1]["5001"]["id"] = "5002"
    with pytest.raises(MessagingError):
        services.send_reply(message=target, body="Thanks!")
    assert target.replies.get().status == "unknown"


def test_idempotent_second_send_cannot_duplicate_message(target, sent_wire):
    from apps.inbox import services

    services.send_reply(message=target, body="Thanks!")
    with pytest.raises(services.ReplyStateError):
        services.send_reply(message=target, body="Thanks!")
    assert len(sent_wire[0]) == 2 and target.replies.count() == 1


def test_history_row_not_overdue_in_feed(target, client, org_owner):
    from django.urls import reverse

    from apps.members.models import WorkspaceMembership

    WorkspaceMembership.objects.create(workspace=target.workspace, user=org_owner, workspace_role="owner")
    client.force_login(org_owner)
    InboxSLAConfig.objects.create(workspace=target.workspace, is_active=True, target_response_minutes=5)
    feed = client.get(reverse("inbox:feed", args=[target.workspace_id])).content.decode()
    assert str(target.pk) in feed and 'class="sla-countdown ml-auto"' not in feed


def test_owned_response_in_preceding_page_still_counts(account, graph, monkeypatch):
    from providers import threads_inbox

    monkeypatch.setattr(threads_inbox, "PAGE_BUDGET", 2)
    graph["2001/conversation"] = lambda p: (
        page([row()]) if p.get("after") else page([row("3002", mine=True, parent="3001")], "more")
    )
    InboxSyncEngine().sync_all()
    InboxSyncEngine().sync_all()
    assert InboxMessage.objects.get().extra["threads_answered"] is True


def test_same_owner_self_and_forged_link_are_excluded(account, graph):
    graph["2001/conversation"] = page(
        [row("3002") | {"username": "DeSk"}, row() | {"permalink": "https://www.threads.com.fake.example/@x/post/x"}]
    )
    InboxSyncEngine().sync_all()
    assert InboxMessage.objects.get().extra["permalink_url"] == ""


def test_identical_external_ids_in_separate_workspaces(account, graph):
    workspace = Workspace.objects.create(name="second", organization=account.workspace.organization)
    other = SocialAccount.objects.create(
        workspace=workspace,
        platform="threads",
        account_platform_id="1001",
        account_name="Desk",
        oauth_access_token="synthetic2",
    )
    InboxSyncEngine().sync_all()
    InboxSyncEngine().sync_all()
    assert set(InboxMessage.objects.values_list("workspace_id", "social_account_id")) == {
        (workspace.pk, other.pk),
        (account.workspace_id, account.pk),
    }


@pytest.mark.django_db(transaction=True)
def test_two_competing_sends_only_one_publish(target, sent_wire, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import connections

    from apps.inbox import services
    from apps.inbox.models import InboxReply

    barrier = Barrier(2)
    drafts = [services.create_reply_draft(message=target, body="Thanks!").pk for _ in range(2)]

    def attempt(pk):
        try:
            d = InboxReply.objects.get(pk=pk)
            barrier.wait(timeout=8)
            try:
                return services.send_reply_now(d).status
            except services.ReplyStateError:
                return "blocked"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(attempt, drafts)) == ["blocked", "sent"]
    assert len(sent_wire[0]) == 2 and target.replies.filter(status="sent").count() == 1


def test_failed_transfer_survives_full_transaction_loss(target, sent_wire, monkeypatch):
    from apps.inbox import services
    from apps.inbox.models import InboxReply

    draft = services.create_reply_draft(message=target, body="Thanks!")
    real = InboxReply.save

    def fail(self, *a, **kw):
        if self.status == "sent":
            raise RuntimeError("simulated local write loss")
        return real(self, *a, **kw)

    monkeypatch.setattr(InboxReply, "save", fail)
    with pytest.raises(RuntimeError):
        services.send_reply_now(draft)
    draft.refresh_from_db()
    assert draft.status == "unknown"
    with pytest.raises(services.ReplyStateError):
        services.send_reply_now(draft)
    assert len(sent_wire[0]) == 2


@pytest.mark.parametrize("stream", ["roots", "comments"])
@pytest.mark.parametrize("cycle", [8, 9, 17])
def test_review_cyclic_resume_returns_to_head(account, graph, stream, cycle):
    import json

    state = {"owner": "1001", "pending": [], "posts": "A", "comments": ""}
    if stream == "comments":
        state.update(pending=[root()], comments="A", posts="")
    account.inbox_initial_backfill_cursor = json.dumps(state)
    account.save()

    def cycle_pages(params):
        key = params["after"]
        return page([], chr(ord("A") + (ord(key) - ord("A") + 1) % cycle))

    edge = "me/threads" if stream == "roots" else "2001/conversation"
    prior = graph[edge]
    graph[edge] = cycle_pages
    for _ in range((cycle + 7) // 8):
        InboxSyncEngine().sync_all()
        account.refresh_from_db()
        if not account.inbox_initial_backfill_cursor:
            break
    assert not account.inbox_initial_backfill_cursor and account.inbox_last_deep_sweep_at is None
    graph[edge] = prior
    InboxSyncEngine().sync_all()
    account.refresh_from_db()
    assert account.inbox_last_deep_sweep_at and InboxMessage.objects.count() == 1


@pytest.mark.django_db(transaction=True)
def test_review_lock_interleaving(target, sent_wire):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from django.db import connection, connections

    from apps.inbox import services
    from apps.inbox.models import InboxReply

    a, b = [services.create_reply_draft(message=target, body="Thanks!").pk for _ in range(2)]
    reserved = Event()
    competing = Event()
    phase2 = Event()
    order = {"a": [], "b": []}

    def worker(name, pk):
        def trace(execute, sql, params, many, context):
            if "FOR UPDATE" not in sql:
                return execute(sql, params, many, context)
            if '"inbox_reply"' in sql:
                if name == "a" and len(order[name]) == 2:
                    reserved.set()
                    assert competing.wait(6)
                return execute(sql, params, many, context)
            table = (
                "account"
                if '"social_accounts_social_account"' in sql
                else "message"
                if '"inbox_message"' in sql
                else None
            )
            if not table:
                return execute(sql, params, many, context)
            order[name].append(table)
            if name == "a" and len(order[name]) == 3:
                phase2.set()
            result = execute(sql, params, many, context)
            if name == "b" and len(order[name]) == 1:
                competing.set()
                assert phase2.wait(6)
            return result

        try:
            if name == "b":
                assert reserved.wait(6)
            with connection.execute_wrapper(trace):
                try:
                    return services.send_reply_now(InboxReply.objects.get(pk=pk)).status
                except services.ReplyStateError:
                    return "blocked"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(worker, "a", a), pool.submit(worker, "b", b)]
        assert [f.result(timeout=15) for f in futures] == ["sent", "blocked"]
    assert order == {"a": ["account", "message"] * 2, "b": ["account", "message"]}
    assert len(sent_wire[0]) == 2 and not target.replies.filter(status="unknown").exists()


@pytest.mark.parametrize("channel", ["rest", "rest-draft", "mcp", "web"])
def test_review_commit_loss_does_not_suggest_retry(channel, target, sent_wire, org_owner, monkeypatch, client):
    from django.urls import reverse

    from apps.api_keys.services import issue_api_key
    from apps.inbox import services
    from apps.inbox.models import InboxReply
    from apps.mcp.tests.test_inbox_tools import _call, _SecureClient
    from apps.members.models import PERMISSION_KEYS, WorkspaceMembership

    WorkspaceMembership.objects.create(user=org_owner, workspace=target.workspace, workspace_role="owner")
    key = issue_api_key(
        workspace=target.workspace,
        social_accounts=[target.social_account],
        issued_by=org_owner,
        name="test",
        permissions=list(PERMISSION_KEYS),
    )
    api = _SecureClient(HTTP_AUTHORIZATION=f"Bearer {key.plaintext_token}")
    save = InboxReply.save

    def fail(self, *a, **kw):
        if self.status == "sent":
            raise RuntimeError("synthetic commit interruption")
        return save(self, *a, **kw)

    monkeypatch.setattr(InboxReply, "save", fail)
    if channel == "rest":
        res = api.post(
            f"/api/v1/inbox/{target.pk}/replies",
            data={"body": "Thanks!", "send": True},
            content_type="application/json",
        )
        assert res.status_code == 502
        text = res.json()["detail"]
    elif channel == "rest-draft":
        draft = services.create_reply_draft(message=target, body="Thanks!")
        res = api.post(f"/api/v1/inbox/replies/{draft.pk}/send")
        assert res.status_code == 502
        text = res.json()["detail"]
    elif channel == "mcp":
        _, data = _call(api, "send_reply", {"message_id": str(target.pk), "body": "Thanks!"})
        text = str(data["error"])
    else:
        client.force_login(org_owner)
        res = client.post(reverse("inbox:send_reply", args=[target.workspace_id, target.pk]), {"body": "Thanks!"})
        text = res.content.decode()
        assert res.headers.get("HX-Reply-Failed") == "1"
    draft = target.replies.get()
    assert draft.status == "unknown" and not draft.sent_at and not draft.platform_reply_id
    assert "Delivery unconfirmed" in text and "Reply not sent" not in text and "try again" not in text.lower()
    with pytest.raises(services.ReplyStateError):
        services.send_reply_now(draft)
    assert len(sent_wire[0]) == 2


def test_review_failed_persistence_and_failed_readback_is_unknown(target, sent_wire, monkeypatch):
    from apps.inbox import services
    from apps.inbox.models import InboxReply

    real_save = InboxReply.save
    real_refresh = InboxReply.refresh_from_db
    draft = services.create_reply_draft(message=target, body="Thanks!")

    def broken_save(self, *args, **kwargs):
        if self.status == "sent":
            raise RuntimeError("synthetic commit interruption")
        return real_save(self, *args, **kwargs)

    def broken_read(self, *args, **kwargs):
        if kwargs.get("fields"):
            raise RuntimeError("unavailable")
        return real_refresh(self, *args, **kwargs)

    monkeypatch.setattr(InboxReply, "save", broken_save)
    monkeypatch.setattr(InboxReply, "refresh_from_db", broken_read)
    with pytest.raises(RuntimeError):
        services.send_reply_now(draft)
    assert draft.status == "unknown" and not draft.platform_reply_id and draft.sent_at is None
    assert "Delivery unconfirmed" in services.delivery_error(draft)
    assert target.replies.get().status == "unknown" and len(sent_wire[0]) == 2


def test_review_distinct_pages_across_three_cycles_finish(account, graph):
    def roots(p):
        pos = int(p.get("after", "0"))
        return page([], str(pos + 1)) if pos < 18 else page([root()])

    graph["me/threads"] = roots
    for _ in range(3):
        InboxSyncEngine().sync_all()
    account.refresh_from_db()
    assert account.inbox_last_deep_sweep_at and not account.inbox_initial_backfill_cursor
    assert InboxMessage.objects.get().platform_message_id == "3001"
