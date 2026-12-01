"""Backend contracts for rows and mutations of web-inbox DM conversations."""

from datetime import timedelta
from uuid import uuid4

import pytest
from django.db.models import Q
from django.http import Http404
from django.urls import reverse
from django.utils import timezone

from apps.inbox.conversations import conversation_feed
from apps.inbox.models import InboxMessage, InboxReply, InternalNote
from apps.inbox.views import _detail_context
from apps.members.models import WorkspaceMembership
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace


@pytest.fixture
def desk(client, inbox_account, org_owner, settings):
    workspace = inbox_account.workspace
    WorkspaceMembership.objects.create(user=org_owner, workspace=workspace, workspace_role="owner")
    client.force_login(org_owner)
    # These tests inspect view context and database state, independent of the HTML.
    panels = {f"inbox/partials/{name}.html": "" for name in ("_message_list", "_message_panel")}
    settings.TEMPLATES = [
        {
            "BACKEND": "django.template.backends.django.DjangoTemplates",
            "OPTIONS": {"loaders": [("django.template.loaders.locmem.Loader", panels)]},
        }
    ]
    return workspace, inbox_account


def incoming(account, *, minutes=0, **changes):
    fields = {
        "workspace": account.workspace,
        "social_account": account,
        "platform_message_id": str(uuid4()),
        "message_type": InboxMessage.MessageType.DM,
        "sender_name": "Customer",
        "received_at": timezone.now() + timedelta(minutes=minutes),
    }
    return InboxMessage.objects.create(**(fields | changes))


def test_search_finds_historical_peer_but_returns_latest_anchor(client, desk):
    workspace, account = desk
    incoming(account, extra={"from": {"id": "peer-41"}}, body="old search target")
    newest = incoming(account, minutes=1, sender_handle="peer-41", body="new preview", status=InboxMessage.Status.OPEN)
    # The same handle is not this peer if provider metadata identifies someone else.
    incoming(account, minutes=2, sender_handle="peer-41", extra={"sender": {"id": "different"}})

    result = client.get(
        reverse("inbox:feed", args=[workspace.pk]), {"q": "search target"}, headers={"HX-Request": "true"}
    )
    assert result.status_code == 200
    rows = list(result.context["inbox_messages"])
    assert [row.pk for row in rows] == [newest.pk]
    assert (rows[0].conversation_count, rows[0].conversation_unread) == (2, 1)
    assert rows[0].conversation_preview == newest.body
    assert rows[0].conversation_activity_at == newest.received_at
    assert not rows[0].conversation_last_outgoing


def test_sent_activity_on_an_old_member_can_win_the_first_page(inbox_account, django_assert_max_num_queries):
    account = inbox_account
    first = incoming(account, minutes=-120, sender_handle="peer")
    newest = incoming(account, minutes=-110, sender_handle="peer", status=InboxMessage.Status.RESOLVED)
    for n in range(6):
        incoming(account, minutes=-10, sender_handle=f"other-{n}")
    now = timezone.now()
    for minutes in (-1, 0):
        sent = InboxReply.objects.create(
            inbox_message=first,
            body=f"sent {minutes}",
            status=InboxReply.Status.SENT,
            sent_at=now + timedelta(minutes=minutes),
        )
    for status in (InboxReply.Status.FAILED, InboxReply.Status.DRAFT):
        InboxReply.objects.create(inbox_message=first, body="not delivered", status=status)
    InternalNote.objects.create(inbox_message=first, body="private note")
    comment = incoming(account, minutes=-90, sender_handle="peer", message_type=InboxMessage.MessageType.COMMENT)
    InboxReply.objects.create(inbox_message=comment, body="comment answer", status=InboxReply.Status.SENT)

    with django_assert_max_num_queries(3):
        rows = conversation_feed(account.workspace_id, Q(), limit=2)
        assert len(rows) == 2
        assert rows[0].pk == newest.pk
        assert rows[0].conversation_preview == sent.body
        assert rows[0].conversation_activity_at == sent.sent_at
        assert rows[0].conversation_last_outgoing
        assert (rows[0].conversation_count, rows[0].conversation_unread) == (4, 1)
        assert rows[0].social_account == account  # Hydrated in bulk, not lazily per result.


def test_detail_context_uses_one_stable_timeline_without_marking_read(inbox_account):
    account = inbox_account
    old = incoming(account, minutes=-10, extra={"sender": {"id": "peer"}})
    stamp = timezone.now()
    a, b = sorted((uuid4(), uuid4()))
    latest = incoming(account, id=b, sender_handle="peer", received_at=stamp)
    tied = incoming(account, id=a, sender_handle="peer", received_at=stamp)
    other = incoming(account, sender_handle="not-peer")
    sent = InboxReply.objects.create(inbox_message=old, body="sent", status=InboxReply.Status.SENT, sent_at=stamp)
    draft = InboxReply.objects.create(inbox_message=old, body="draft")
    failed = InboxReply.objects.create(inbox_message=tied, body="failed", status=InboxReply.Status.FAILED)
    note = InternalNote.objects.create(inbox_message=tied, body="note")
    InternalNote.objects.create(inbox_message=other, body="different customer")

    context = _detail_context(account.workspace, old)
    assert context["message"].pk == latest.pk
    assert context["is_dm_conversation"]
    assert context["conversation_count"] == 4
    assert context["thread"] == [
        ("incoming", old, old.received_at),
        ("incoming", tied, stamp),
        ("incoming", latest, stamp),
        ("reply", sent, stamp),
        ("note", note, note.created_at),
    ]
    assert context["draft_replies"] == [draft, failed]
    assert not InboxMessage.objects.exclude(status=InboxMessage.Status.UNREAD).exists()


def test_open_archived_anchor_marks_only_unread_members_read(client, desk):
    workspace, account = desk
    unread = incoming(account, sender_handle="peer")
    resolved = incoming(account, sender_handle="peer", status=InboxMessage.Status.RESOLVED)
    archived = incoming(account, sender_handle="peer", status=InboxMessage.Status.ARCHIVED)
    other = incoming(account, sender_handle="different")
    comment = incoming(account, sender_handle="peer", message_type=InboxMessage.MessageType.COMMENT)

    response = client.get(
        reverse("inbox:message_detail", args=[workspace.pk, archived.pk]), headers={"HX-Request": "true"}
    )
    assert response.status_code == 200
    assert dict(InboxMessage.objects.values_list("pk", "status")) == {
        unread.pk: InboxMessage.Status.OPEN,
        resolved.pk: InboxMessage.Status.RESOLVED,
        archived.pk: InboxMessage.Status.ARCHIVED,
        other.pk: InboxMessage.Status.UNREAD,
        comment.pk: InboxMessage.Status.UNREAD,
    }


@pytest.mark.parametrize("action", ["assign", "change_status"])
def test_panel_actions_update_only_the_selected_conversation(client, desk, org_owner, action):
    workspace, account = desk
    first = incoming(account, sender_handle="one")
    latest = incoming(account, extra={"sender_id": "one"})
    other = incoming(account, sender_handle="different")
    if action == "assign":
        field, target = "assigned_to_id", org_owner.pk
        data = {"assigned_to": str(org_owner.pk)}
    else:
        field, target = "status", InboxMessage.Status.ARCHIVED
        data = {"status": target}

    response = client.post(reverse(f"inbox:{action}", args=[workspace.pk, first.pk]), data)
    assert response.status_code == 200
    assert response.context["message"].pk == latest.pk
    assert dict(InboxMessage.objects.values_list("pk", field)) == {
        first.pk: target,
        latest.pk: target,
        other.pk: getattr(other, field),
    }


def test_bulk_expands_selected_pairs_without_crossing_accounts_and_keeps_filters(client, desk):
    workspace, a = desk
    b = SocialAccount.objects.create(
        workspace=workspace, platform=a.platform, account_name="Page B", account_platform_id="B"
    )
    a1 = incoming(a, sender_handle="one")
    a2 = incoming(a, sender_handle="one")
    b1 = incoming(b, sender_handle="two")
    b2 = incoming(b, sender_handle="two")
    a_decoy = incoming(a, sender_handle="two")
    b_decoy = incoming(b, sender_handle="one")
    comment = incoming(a, sender_handle="one", message_type=InboxMessage.MessageType.COMMENT)
    archived = incoming(a, sender_handle="one", status=InboxMessage.Status.ARCHIVED)
    elsewhere = Workspace.objects.create(organization=workspace.organization, name="Elsewhere")
    # Even a malformed historic workspace/account pair must not escape the URL's workspace.
    foreign = incoming(a, workspace=elsewhere, sender_handle="one")
    response = client.post(
        reverse("inbox:bulk_action", args=[workspace.pk]) + "?status=unread&type=dm",
        {"message_ids": f"{a1.pk},{a2.pk},{b1.pk},{foreign.pk}", "action": "resolve"},
    )
    assert response.status_code == 200
    assert set(InboxMessage.objects.filter(status=InboxMessage.Status.RESOLVED).values_list("pk", flat=True)) == {
        a1.pk,
        a2.pk,
        b1.pk,
        b2.pk,
    }
    archived.refresh_from_db()
    comment.refresh_from_db()
    foreign.refresh_from_db()
    assert archived.status == InboxMessage.Status.ARCHIVED
    assert comment.status == InboxMessage.Status.UNREAD
    assert foreign.status == InboxMessage.Status.UNREAD
    assert {m.pk for m in response.context["inbox_messages"]} == {a_decoy.pk, b_decoy.pk}


@pytest.mark.parametrize("key", ["sender", "from", "recipient_id", "sender_id"])
def test_scalar_and_nested_peer_ids_override_shared_handles_on_read_and_archive(client, desk, key):
    workspace, account = desk
    first = incoming(account, sender_handle="shared", extra={key: "peer-a"})
    nested = incoming(account, sender_handle="renamed", extra={key: {"id": "peer-a"}})
    other = incoming(account, sender_handle="shared", extra={key: "peer-b"})
    fallback = incoming(account, sender_handle="shared")
    ids = {first.pk, nested.pk}

    response = client.get(
        reverse("inbox:message_detail", args=[workspace.pk, first.pk]), headers={"HX-Request": "true"}
    )
    assert response.status_code == 200
    assert {item.pk for kind, item, _stamp in response.context["thread"] if kind == "incoming"} == ids
    assert set(InboxMessage.objects.filter(status=InboxMessage.Status.OPEN).values_list("pk", flat=True)) == ids
    response = client.post(
        reverse("inbox:bulk_action", args=[workspace.pk]), {"message_ids": str(first.pk), "action": "archive"}
    )
    assert response.status_code == 200
    assert set(InboxMessage.objects.filter(status=InboxMessage.Status.ARCHIVED).values_list("pk", flat=True)) == ids
    assert set(InboxMessage.objects.filter(status=InboxMessage.Status.UNREAD).values_list("pk", flat=True)) == {
        other.pk,
        fallback.pk,
    }


def test_search_matches_only_public_dm_replies_and_counts_the_entire_thread(client, desk):
    workspace, account = desk
    old = incoming(account, minutes=-10, sender_handle="peer")
    newest = incoming(account, sender_handle="peer")
    for body in ("first answer", "second answer"):
        InboxReply.objects.create(inbox_message=old, body=body, status=InboxReply.Status.SENT)
    other = incoming(account, sender_handle="someone-else")
    for status in (InboxReply.Status.FAILED, InboxReply.Status.DRAFT):
        InboxReply.objects.create(inbox_message=other, body="first answer", status=status)
    InternalNote.objects.create(inbox_message=other, body="first answer")
    comment = incoming(account, message_type=InboxMessage.MessageType.COMMENT)
    InboxReply.objects.create(inbox_message=comment, body="first answer", status=InboxReply.Status.SENT)

    result = client.get(
        reverse("inbox:feed", args=[workspace.pk]), {"q": "first answer"}, headers={"HX-Request": "true"}
    )
    assert result.status_code == 200
    assert [(m.pk, m.conversation_count, m.conversation_preview) for m in result.context["inbox_messages"]] == [
        (newest.pk, 4, "second answer")
    ]


def test_unknown_business_and_echo_peers_never_join_other_rows(inbox_account):
    account = inbox_account
    account.webhook_target_id = "linked-page"
    account.save(update_fields=["webhook_target_id"])
    rows = []
    for handle, extra in (
        ("", {"recipient": {"id": "linked-page"}, "conversation_id": "opaque-thread"}),
        ("Unknown", {}),
        ("Two Words", {}),
        ("shared", {"sender_id": ["not", "a", "scalar"]}),
        ("shared", {"sender": account.account_platform_id}),
        ("shared", {"from": {"id": account.webhook_target_id}}),
        ("peer", {"is_echo": True}),
        ("peer", {"message": {"is_echo": True}}),
    ):
        rows.extend(incoming(account, sender_handle=handle, extra=extra) for _ in range(2))
    rows.append(incoming(account, sender_handle="peer"))
    page = conversation_feed(account.workspace_id, Q(), limit=len(rows))
    assert {m.pk for m in page} == {m.pk for m in rows}
    assert all(m.conversation_count == 1 for m in page)


def test_detail_context_rejects_a_message_from_another_workspace(inbox_account):
    other = Workspace.objects.create(organization=inbox_account.workspace.organization, name="Other")
    message = incoming(inbox_account, sender_handle="peer")
    with pytest.raises(Http404):
        _detail_context(other, message)
