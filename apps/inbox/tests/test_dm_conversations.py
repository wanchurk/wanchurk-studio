"""The web inbox presents one-to-one DMs as conversations, not individual tickets."""

from datetime import timedelta
from html.parser import HTMLParser
from unittest.mock import patch

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.inbox.models import InboxMessage, InboxReply, InternalNote
from apps.members.models import WorkspaceMembership
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace
from providers.types import ReplyResult


class InboxRows(HTMLParser):
    def __init__(self, response):
        super().__init__()
        assert response.status_code == 200
        self.ids = []
        self.feed(response.content.decode())

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "inbox-row" in (attrs.get("class") or "").split():
            self.ids.append(attrs["id"])


@pytest.fixture
def desk(client, inbox_account, org_owner):
    workspace = inbox_account.workspace
    WorkspaceMembership.objects.create(workspace=workspace, user=org_owner, workspace_role="owner")
    client.force_login(org_owner)
    return workspace, inbox_account


def incoming(account, number, *, peer="customer-41", name="Riley", body=None, **changes):
    fields = {
        "workspace": account.workspace,
        "social_account": account,
        "platform_message_id": f"event-{number}",
        "message_type": InboxMessage.MessageType.DM,
        "sender_name": name,
        "sender_handle": peer,
        "extra": {"sender_id": peer},
        "body": body or f"Incoming line {number:03}.",
        "received_at": timezone.now() - timedelta(days=1) + timedelta(minutes=number),
    }
    return InboxMessage.objects.create(**(fields | changes))


def test_ten_dms_make_one_row_and_one_complete_conversation(client, desk):
    workspace, account = desk
    messages = [incoming(account, n) for n in range(1, 11)]
    url = reverse("inbox:feed", args=[workspace.pk])
    result = client.get(url, headers={"HX-Request": "true"})
    assert result.status_code == 200
    rows = result.content.decode()
    assert InboxRows(result).ids == [f"msg-{messages[-1].pk}"]
    assert messages[-1].body in rows
    panel = client.get(
        reverse("inbox:message_detail", args=[workspace.pk, messages[0].pk]), headers={"HX-Request": "true"}
    )
    assert panel.status_code == 200
    history = panel.content.decode()
    assert all(history.count(m.body) == 1 for m in messages)
    assert [history.index(m.body) for m in messages] == sorted(history.index(m.body) for m in messages)


def test_an_old_dm_link_opens_only_its_contacts_history_and_preserves_others(client, desk):
    workspace, account = desk
    old = incoming(account, 1, name="Old display name", extra={"sender": {"id": "customer-41"}})
    latest = incoming(account, 2, name="New display name")
    other_peer = incoming(account, 3, peer="someone-else", name=latest.sender_name)
    second_page = SocialAccount.objects.create(
        workspace=workspace, platform=account.platform, account_platform_id="page-2", account_name="Page two"
    )
    other_account = incoming(second_page, 4)
    other_workspace = Workspace.objects.create(name="Separate workspace", organization=workspace.organization)
    external_page = SocialAccount.objects.create(
        workspace=other_workspace, platform="facebook", account_platform_id="page-3", account_name="Private page"
    )
    unrelated = incoming(external_page, 5)
    comment = incoming(account, 6, message_type=InboxMessage.MessageType.COMMENT)
    saved = incoming(account, 7, status=InboxMessage.Status.RESOLVED)
    url = reverse("inbox:message_detail", args=[workspace.pk, old.pk])
    res = client.get(url)
    html = res.content.decode()
    assert res.status_code == 200
    assert all(m.body in html for m in (old, latest, saved))
    for m in (other_peer, other_account, unrelated, comment):
        assert m.body not in html
        m.refresh_from_db()
        assert m.status == InboxMessage.Status.UNREAD
    for m in (old, latest):
        m.refresh_from_db()
        assert m.status == InboxMessage.Status.OPEN
    saved.refresh_from_db()
    assert saved.status == InboxMessage.Status.RESOLVED
    assert client.get(reverse("inbox:message_detail", args=[workspace.pk, unrelated.pk])).status_code == 404


def test_old_text_search_and_reply_use_current_conversation(client, desk, org_owner):
    workspace, account = desk
    old = incoming(account, 1, body="Question about the indigo strap.")
    newest = incoming(account, 4, body="Will the replacement fit?")
    sent = InboxReply.objects.create(
        inbox_message=old,
        author=org_owner,
        body="Yes, the strap is adjustable.",
        status=InboxReply.Status.SENT,
        sent_at=old.received_at + timedelta(minutes=1),
    )
    note = InternalNote.objects.create(inbox_message=old, body="Packaging note for staff only.", author=org_owner)
    draft = InboxReply.objects.create(inbox_message=old, body="Unsent response for review.", author=org_owner)
    feed = client.get(reverse("inbox:feed", args=[workspace.pk]), {"q": "indigo strap"}, headers={"HX-Request": "true"})
    assert InboxRows(feed).ids == [f"msg-{newest.pk}"]
    assert newest.body in feed.content.decode()
    assert note.body not in feed.content.decode() and draft.body not in feed.content.decode()
    panel = client.get(reverse("inbox:message_detail", args=[workspace.pk, old.pk]), headers={"HX-Request": "true"})
    assert panel.status_code == 200
    html = panel.content.decode()
    assert html.index(old.body) < html.index(sent.body) < html.index(newest.body)
    assert note.body in html and draft.body in html
    assert reverse("inbox:send_reply", args=[workspace.pk, newest.pk]) in html


def test_large_thread_does_not_crowd_out_other_contacts(client, desk):
    workspace, account = desk
    other = incoming(account, 0, peer="a-second-customer")
    burst = [incoming(account, n) for n in range(1, 57)]
    feed = client.get(reverse("inbox:feed", args=[workspace.pk]), headers={"HX-Request": "true"})
    assert InboxRows(feed).ids == [f"msg-{burst[-1].pk}", f"msg-{other.pk}"]


def test_reply_from_thread_uses_correct_provider_recipient_and_counts_only_sent(client, desk):
    workspace, account = desk
    first = incoming(account, 1)
    now = timezone.now() - timedelta(minutes=4)
    latest = incoming(
        account, 2, extra={"sender": {"id": "customer-41"}, "platform_timestamp": now.isoformat()}, received_at=now
    )
    other = incoming(account, 3, peer="other-person")
    feed_url = reverse("inbox:feed", args=[workspace.pk])
    one_thread = reverse("inbox:message_detail", args=[workspace.pk, first.pk])
    post_url = reverse("inbox:send_reply", args=[workspace.pk, latest.pk])
    assert post_url in client.get(one_thread, headers={"HX-Request": "true"}).content.decode()
    with (
        patch("apps.publisher.engine._resolve_publish_credentials", return_value={}),
        patch("apps.inbox.services.get_provider") as adapter,
    ):
        send = adapter.return_value.reply_to_message
        send.return_value = ReplyResult(platform_message_id="synthetic-delivery")
        ok = client.post(post_url, {"body": "Replacement confirmed."}, headers={"HX-Request": "true"})
        assert ok.status_code == 200 and not ok.has_header("HX-Reply-Failed")
        assert send.call_args.kwargs["message_id"] == latest.platform_message_id
        assert send.call_args.kwargs["extra"]["recipient_id"] == "customer-41"
        send.side_effect = RuntimeError("simulated provider failure")
        failed = client.post(post_url, {"body": "Could not deliver."}, headers={"HX-Request": "true"})
        assert failed["HX-Reply-Failed"] == "1"
    assert not InboxReply.objects.filter(inbox_message=other).exists()
    assert list(
        InboxReply.objects.filter(inbox_message=latest, status=InboxReply.Status.SENT).values_list("body", flat=True)
    ) == ["Replacement confirmed."]
    result = client.get(feed_url, headers={"HX-Request": "true"})
    assert InboxRows(result).ids == [f"msg-{latest.pk}", f"msg-{other.pk}"]
    assert 'data-dm-count="3"' in result.content.decode()
    assert "Replacement confirmed." in result.content.decode() and "Could not deliver." not in result.content.decode()
