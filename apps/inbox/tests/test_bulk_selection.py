"""Visible desktop inbox selections and unsaved inputs belong to a conversation, not its newest message."""

from datetime import timedelta
from html.parser import HTMLParser
from uuid import uuid4

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.inbox.models import InboxMessage
from apps.members.models import CustomRole, WorkspaceMembership
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace


class Markup(HTMLParser):
    def __init__(self, response):
        super().__init__()
        assert response.status_code == 200
        self.elements = []
        self.feed(response.content.decode())

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))

    def matching(self, tag, attr):
        return [attrs for name, attrs in self.elements if name == tag and attr in attrs]


@pytest.fixture
def desk(client, inbox_account, org_owner):
    WorkspaceMembership.objects.create(workspace=inbox_account.workspace, user=org_owner, workspace_role="owner")
    client.force_login(org_owner)
    return inbox_account


def incoming(account, peer, **fields):
    defaults = {
        "workspace": account.workspace,
        "social_account": account,
        "platform_message_id": str(uuid4()),
        "message_type": InboxMessage.MessageType.DM,
        "sender_name": "Same display name",
        "extra": {"sender_id": peer},
        "received_at": timezone.now(),
    }
    return InboxMessage.objects.create(**(defaults | fields))


def test_unsaved_reply_and_note_keep_their_own_thread_when_latest_anchor_changes(client, desk):
    old = incoming(desk, "customer")
    other_peer = incoming(desk, "another-customer")
    other_account = SocialAccount.objects.create(
        workspace=desk.workspace, platform=desk.platform, account_platform_id="other-page", account_name="Other page"
    )
    other_inbox = incoming(other_account, "customer")

    def compose_key(message):
        url = reverse("inbox:message_detail", args=[message.workspace_id, message.pk])
        forms = Markup(client.get(url, headers={"HX-Request": "true"})).matching("form", "data-compose-for")
        assert {form["data-compose-field"] for form in forms} == {"replyText", "noteText"}
        keys = {form["data-compose-for"] for form in forms}
        assert len(keys) == 1 and all(keys)
        return keys.pop()

    key = compose_key(old)
    assert len({key, compose_key(other_peer), compose_key(other_inbox)}) == 3
    newest = incoming(desk, "customer", sender_name="Renamed", received_at=old.received_at + timedelta(minutes=1))
    assert compose_key(old) == compose_key(newest) == key


def test_mark_read_intersects_selected_threads_with_current_page_and_only_changes_unread(client, desk, monkeypatch):
    monkeypatch.setattr("apps.inbox.views.MESSAGES_PER_PAGE", 2)
    now = timezone.now()
    off_page = incoming(desk, "older-match", body="visible", received_at=now - timedelta(days=1))
    no_match = incoming(desk, "different-search", body="something else")
    other_account = SocialAccount.objects.create(
        workspace=desk.workspace, platform=desk.platform, account_platform_id="other", account_name="Other"
    )
    other = incoming(other_account, "customer", body="visible")
    space = Workspace.objects.create(name="Separate", organization=desk.workspace.organization)
    foreign = incoming(other_account, "customer", workspace=space, body="visible")
    old = incoming(desk, "customer", body="visible")
    resolved = incoming(desk, "customer", status="resolved")
    archived = incoming(desk, "customer", status="archived")
    newest = incoming(desk, "customer", received_at=now + timedelta(minutes=1))
    comment = incoming(desk, "customer", message_type="comment", body="visible", received_at=now + timedelta(minutes=2))

    query = f"?q=visible&account={desk.pk}&status=unread"
    feed = reverse("inbox:feed", args=[desk.workspace_id])
    assert [m.pk for m in client.get(feed + query).context["inbox_messages"]] == [comment.pk, newest.pk]
    # A stale selection/retry contains an old anchor plus rows no longer on this page.
    submitted = [comment, old, old, other, off_page, no_match, foreign]
    data = {"action": "mark_read", "message_ids": ",".join(str(m.pk) for m in submitted)}
    url = reverse("inbox:bulk_action", args=[desk.workspace_id]) + query
    expected = dict(InboxMessage.objects.values_list("pk", "status"))
    expected.update({m.pk: "open" for m in (comment, old, newest)})
    assert expected[resolved.pk] == "resolved" and expected[archived.pk] == "archived"
    response = client.post(url, data)
    assert response.status_code == 200
    assert dict(InboxMessage.objects.values_list("pk", "status")) == expected
    # Newly visible rows are not auto-selected by a replay of a genuine prior selection.
    replay = {"action": "mark_read", "message_ids": f"{comment.pk},{old.pk}"}
    assert client.post(url, replay).status_code == 200
    assert dict(InboxMessage.objects.values_list("pk", "status")) == expected


def test_feed_offers_selection_before_any_row_is_checked_and_exports_current_anchors(client, desk):
    url = reverse("inbox:feed", args=[desk.workspace_id])
    empty = Markup(client.get(url))
    master = [a for a in empty.matching("input", "id") if a["id"] == "inbox-select-visible"]
    assert len(master) == 1, "The page must offer a master checkbox even with nothing selected"
    assert master[0]["type"] == "checkbox" and master[0]["aria-controls"] == "inbox-message-list"
    assert "disabled" in master[0]
    assert any(a.get("role") == "status" for _, a in empty.elements)
    actions = [a for a in empty.matching("button", "hx-post") if a.get("name") == "action"]
    assert {a["value"] for a in actions} == {"mark_read", "resolve", "archive", "assign"}
    assert all("disabled" in a for a in actions)

    first = incoming(desk, "peer")
    singleton = incoming(desk, "peer", message_type="comment", status="archived")

    def choices():
        page = Markup(client.get(url, headers={"HX-Request": "true"}))
        return {a["value"]: a for a in page.matching("input", "data-conversation-key")}

    before = choices()
    assert set(before) == {str(first.pk), str(singleton.pk)}
    assert "data-unread" in before[str(first.pk)] and "data-unread" not in before[str(singleton.pk)]
    latest = incoming(desk, "peer", status="resolved", received_at=first.received_at + timedelta(minutes=1))
    after = choices()
    assert set(after) == {str(latest.pk), str(singleton.pk)}
    assert after[str(latest.pk)]["data-conversation-key"] == before[str(first.pk)]["data-conversation-key"]
    assert after[str(latest.pk)]["data-conversation-key"] != after[str(singleton.pk)]["data-conversation-key"]
    assert "data-unread" in after[str(latest.pk)]  # Older member unread, despite the resolved anchor.


def test_read_only_inbox_has_no_bulk_choices_or_action(client, desk, org_owner):
    role = CustomRole.objects.create(
        organization=desk.workspace.organization, name="Inbox reader", permissions={"use_inbox": True}
    )
    WorkspaceMembership.objects.filter(workspace=desk.workspace, user=org_owner).update(custom_role=role)
    message = incoming(desk, "reader")
    feed = reverse("inbox:feed", args=[desk.workspace_id])
    for headers in ({}, {"HX-Request": "true"}):
        page = Markup(client.get(feed, headers=headers))
        assert not page.matching("input", "data-conversation-key")
        assert not any(a.get("id") == "inbox-select-visible" for _, a in page.elements)
    response = client.post(
        reverse("inbox:bulk_action", args=[desk.workspace_id]), {"action": "mark_read", "message_ids": str(message.pk)}
    )
    assert response.status_code == 403
    message.refresh_from_db()
    assert message.status == "unread"


@pytest.mark.parametrize(
    "bad_ids",
    [",,", "not-a-message", ",".join(str(uuid4()) for _ in range(51))],
    ids=["empty", "malformed", "over-limit"],
)
def test_rejects_invalid_or_unbounded_bulk_choices(client, desk, bad_ids):
    message = incoming(desk, "unchanged")
    url = reverse("inbox:bulk_action", args=[desk.workspace_id])
    response = client.post(url, {"action": "mark_read", "message_ids": bad_ids})
    assert response.status_code == 400
    message.refresh_from_db()
    assert message.status == "unread"


def test_replay_of_the_same_mark_read_request_leaves_newly_visible_rows_unread(client, desk, monkeypatch):
    monkeypatch.setattr("apps.inbox.views.MESSAGES_PER_PAGE", 1)
    older = incoming(desk, "next-in-queue")
    current = incoming(desk, "first-in-queue", received_at=older.received_at + timedelta(minutes=1))
    url = reverse("inbox:bulk_action", args=[desk.workspace_id]) + "?status=unread"
    post = {"action": "mark_read", "message_ids": str(current.pk)}
    for _ in range(2):
        response = client.post(url, post)
        assert response.status_code == 200
        assert [m.pk for m in response.context["inbox_messages"]] == [older.pk]
        assert dict(InboxMessage.objects.values_list("pk", "status")) == {current.pk: "open", older.pk: "unread"}


def test_custom_role_without_access_to_the_feed_cannot_bulk_mark_it(client, desk, org_owner):
    role = CustomRole.objects.create(
        organization=desk.workspace.organization, name="No inbox access", permissions={"reply_from_inbox": True}
    )
    WorkspaceMembership.objects.filter(workspace=desk.workspace, user=org_owner).update(custom_role=role)
    message = incoming(desk, "unchanged")
    assert client.get(reverse("inbox:feed", args=[desk.workspace_id])).status_code == 403
    response = client.post(
        reverse("inbox:bulk_action", args=[desk.workspace_id]), {"action": "mark_read", "message_ids": str(message.pk)}
    )
    assert response.status_code == 403
    message.refresh_from_db()
    assert message.status == "unread"
