"""Bulk assignment is an explicit, single-teammate change to the selected conversations only."""

from datetime import timedelta
from uuid import uuid4

import pytest
from django.test.html import parse_html
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.inbox.models import InboxMessage, InboxReply, InternalNote
from apps.members.models import CustomRole, WorkspaceMembership
from apps.notifications.models import Notification
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace


@pytest.fixture
def desk(client, inbox_workspace, org_owner):
    WorkspaceMembership.objects.create(workspace=inbox_workspace, user=org_owner, workspace_role="owner")
    client.force_login(org_owner)
    return inbox_workspace


def teammate(workspace, name, *, active=True, role="editor", custom_role=None):
    user = User.objects.create_user(
        email=f"{name}@example.com", name=name, is_active=active, tos_accepted_at=timezone.now()
    )
    return WorkspaceMembership.objects.create(
        workspace=workspace, user=user, workspace_role=role, custom_role=custom_role
    )


@pytest.mark.parametrize("target", ["missing", "empty", "malformed", "misplaced-dash", "multiple"])
def test_bulk_assignment_requires_exactly_one_valid_target(client, desk, inbox_message, org_owner, target):
    inbox_message.assigned_to = org_owner
    inbox_message.save(update_fields=["assigned_to"])
    original = InboxMessage.objects.values().get(pk=inbox_message.pk)
    post = {"action": "assign", "message_ids": str(inbox_message.pk)}
    if target != "missing":
        other = teammate(desk, "fixture-available").user_id
        post["value"] = {
            "empty": "",
            "malformed": "not-a-uuid",
            "misplaced-dash": str(other).replace("-", "--", 1),
            "multiple": [org_owner.pk, other],
        }[target]
    client.raise_request_exception = False
    response = client.post(reverse("inbox:bulk_action", args=[desk.pk]), post)
    assert response.status_code == 400
    assert InboxMessage.objects.values().get(pk=inbox_message.pk) == original


@pytest.mark.parametrize("target", ["unknown", "foreign", "removed", "inactive", "no-inbox", "custom-denied"])
def test_bulk_assignment_rechecks_recipient_at_submission(client, desk, inbox_message, target):
    foreign = Workspace.objects.create(organization=desk.organization, name="Other fixture desk")
    member = teammate(foreign if target == "foreign" else desk, "fixture-target")
    target_id = member.user_id if target != "unknown" else uuid4()
    if target == "removed":
        member.delete()
    elif target == "inactive":
        User.objects.filter(pk=target_id).update(is_active=False)
    elif target == "no-inbox":
        WorkspaceMembership.objects.filter(pk=member.pk).update(workspace_role="viewer")
    elif target == "custom-denied":
        denied = CustomRole.objects.create(
            organization=desk.organization, name="No queue", permissions={"use_inbox": False}
        )
        WorkspaceMembership.objects.filter(pk=member.pk).update(custom_role=denied)
    original = InboxMessage.objects.values().get(pk=inbox_message.pk)
    response = client.post(
        reverse("inbox:bulk_action", args=[desk.pk]),
        {"action": "assign", "message_ids": str(inbox_message.pk), "value": str(target_id)},
    )
    assert InboxMessage.objects.values().get(pk=inbox_message.pk) == original
    assert response.status_code == 400


def elements(node, tag):
    for child in node.children:
        if not isinstance(child, str):
            if child.name == tag:
                yield child
            yield from elements(child, tag)


def test_toolbar_offers_one_scoped_teammate_and_a_separate_assign_button(client, desk, org_owner):
    eligible = teammate(desk, "fixture-editor")
    queue_role = CustomRole.objects.create(
        organization=desk.organization, name="Queue access", permissions={"use_inbox": True}
    )
    custom = teammate(desk, "fixture-queue", role="viewer", custom_role=queue_role)
    teammate(desk, "fixture-inactive", active=False)
    teammate(desk, "fixture-no-queue", role="viewer")
    teammate(Workspace.objects.create(organization=desk.organization, name="Separate"), "fixture-foreign")
    response = client.get(reverse("inbox:feed", args=[desk.pk]))
    assert response.status_code == 200
    page = parse_html(response.content.decode())
    choices = [select for select in elements(page, "select") if dict(select.attributes).get("name") == "value"]
    assert len(choices) == 1, "Expected one teammate chooser on the bulk toolbar"
    picker = choices[0]
    assert "multiple" not in dict(picker.attributes) and "hx-post" not in dict(picker.attributes)
    assert {dict(option.attributes)["value"] for option in elements(picker, "option")} == {
        "",
        str(org_owner.pk),
        str(eligible.user_id),
        str(custom.user_id),
    }
    actions = [
        attrs for button in elements(page, "button") if (attrs := dict(button.attributes)).get("value") == "assign"
    ]
    assert len(actions) == 1 and actions[0]["type"] == "button"
    assert actions[0]["hx-post"] == reverse("inbox:bulk_action", args=[desk.pk])


@pytest.mark.parametrize(
    ("language", "explanation"),
    [
        ("en", "This member is unavailable. Choose another member."),
        ("zh", "该成员无法接收分配，请选择其他成员。"),
    ],
)
def test_stale_recipient_has_a_localized_inline_error(client, desk, inbox_message, language, explanation):
    member = teammate(desk, "fixture-leaving")
    client.cookies["ui_lang"] = language
    page = client.get(reverse("inbox:feed", args=[desk.pk])).content.decode()
    assert str(member.user_id) in page
    member.delete()
    response = client.post(
        reverse("inbox:bulk_action", args=[desk.pk]),
        {"action": "assign", "message_ids": str(inbox_message.pk), "value": str(member.user_id)},
        headers={"HX-Request": "true"},
    )
    assert response.status_code == 400 and response.content.decode() == explanation
    assert 'data-inline-error="#inbox-bulk-assignment-error"' in page
    assert any(
        dict(el.attributes).get("role") == "alert" and dict(el.attributes).get("id") == "inbox-bulk-assignment-error"
        for el in elements(parse_html(page), "p")
    )
    inbox_message.refresh_from_db()
    assert inbox_message.assigned_to_id is None


def incoming(account, label, *, peer=None, **fields):
    return InboxMessage.objects.create(
        social_account=account,
        workspace=account.workspace,
        platform_message_id=label,
        message_type="dm" if peer else "comment",
        sender_name=label,
        body=f"Fixture message: {label}",
        extra={"sender_id": peer} if peer else {},
        **({"received_at": timezone.now()} | fields),
    )


def test_only_assigns_current_selected_conversations_without_other_effects(
    client, desk, inbox_account, org_owner, monkeypatch, mailoutbox, django_capture_on_commit_callbacks
):
    monkeypatch.setattr("apps.inbox.views.MESSAGES_PER_PAGE", 3)
    member = teammate(desk, "fixture-recipient")
    old = incoming(inbox_account, "older", peer="thread", status="archived", assigned_to=org_owner)
    current = incoming(inbox_account, "newer", peer="thread", sentiment="positive", sentiment_source="manual")
    selected = incoming(inbox_account, "selected-comment", status="resolved")
    sibling = incoming(inbox_account, "unselected-sibling", peer="second-thread", assigned_to=org_owner)
    off_page = incoming(inbox_account, "older-page", received_at=old.received_at - timedelta(days=1))
    foreign = Workspace.objects.create(organization=desk.organization, name="Separate desk")
    hidden = []
    for workspace in (desk, foreign):
        account = SocialAccount.objects.create(
            workspace=workspace, platform="facebook", account_platform_id=str(workspace.pk)
        )
        hidden.append(incoming(account, "same-peer", peer="thread"))
    draft = InboxReply.objects.create(inbox_message=old, author=org_owner, body="Unsent fixture draft")
    note = InternalNote.objects.create(inbox_message=sibling, author=org_owner, body="Internal fixture note")
    draft_before = InboxReply.objects.values().get(pk=draft.pk)
    note_before = InternalNote.objects.values().get(pk=note.pk)
    expected = {row["id"]: row for row in InboxMessage.objects.values()}
    for item in (old, current, selected):
        expected[item.pk]["assigned_to_id"] = member.user_id
    query = f"?account={inbox_account.pk}"
    feed = client.get(reverse("inbox:feed", args=[desk.pk]) + query)
    assert {row.pk for row in feed.context["inbox_messages"]} == {current.pk, selected.pk, sibling.pk}

    def unexpected(*args, **kwargs):
        pytest.fail("Bulk assignment must not use notifications or a provider")

    monkeypatch.setattr("apps.inbox.views.notify", unexpected)
    monkeypatch.setattr("apps.inbox.services.get_provider", unexpected)
    with django_capture_on_commit_callbacks() as callbacks:
        response = client.post(
            reverse("inbox:bulk_action", args=[desk.pk]) + query,
            {
                "action": "assign",
                "value": str(member.user_id),
                "message_ids": ",".join(str(m.pk) for m in (old, selected, off_page, *hidden)),
            },
        )
    assert response.status_code == 200
    assert {row["id"]: row for row in InboxMessage.objects.values()} == expected
    assert list(InboxReply.objects.values()) == [draft_before] and list(InternalNote.objects.values()) == [note_before]
    assert not (callbacks or mailoutbox or Notification.objects.exists())


def test_full_page_assignment_keeps_the_regular_bulk_limit(client, desk, inbox_account):
    target = teammate(desk, "fixture-recipient").user_id
    now = timezone.now()
    rows = InboxMessage.objects.bulk_create(
        [
            InboxMessage(
                workspace=desk,
                social_account=inbox_account,
                platform_message_id=f"comment-{i}",
                sender_name="Fixture",
                received_at=now + timedelta(seconds=i),
            )
            for i in range(51)
        ]
    )
    url = reverse("inbox:bulk_action", args=[desk.pk])

    def post(selection):
        return client.post(
            url, {"action": "assign", "value": str(target), "message_ids": ",".join(str(m.pk) for m in selection)}
        )

    assert post(rows).status_code == 400
    assert not InboxMessage.objects.exclude(assigned_to=None).exists()
    assert post(rows[1:]).status_code == 200
    assert set(InboxMessage.objects.filter(assigned_to_id=target).values_list("pk", flat=True)) == {
        r.pk for r in rows[1:]
    }
    # An old, now off-page selection is a no-op, not an invalid assignee.
    assert post(rows[:1]).status_code == 200
    rows[0].refresh_from_db()
    assert rows[0].assigned_to_id is None


@pytest.mark.parametrize(("permission", "feed_status"), [("use_inbox", 200), ("reply_from_inbox", 403)])
def test_actor_needs_both_bulk_permissions(client, desk, inbox_message, org_owner, permission, feed_status):
    member = teammate(desk, "fixture-recipient")
    limited = CustomRole.objects.create(organization=desk.organization, name="Limited", permissions={permission: True})
    WorkspaceMembership.objects.filter(workspace=desk, user=org_owner).update(custom_role=limited)
    feed = client.get(reverse("inbox:feed", args=[desk.pk]))
    assert feed.status_code == feed_status
    assert b'id="inbox-bulk-assignee"' not in feed.content and b'value="assign"' not in feed.content
    before = InboxMessage.objects.values().get(pk=inbox_message.pk)
    response = client.post(
        reverse("inbox:bulk_action", args=[desk.pk]),
        {"action": "assign", "message_ids": str(inbox_message.pk), "value": str(member.user_id)},
    )
    assert response.status_code == 403 and InboxMessage.objects.values().get(pk=inbox_message.pk) == before


@pytest.mark.parametrize(
    ("action", "status"), [("mark_read", "open"), ("resolve", "resolved"), ("archive", "archived")]
)
def test_other_bulk_actions_ignore_the_assignment_value(client, desk, inbox_message, action, status):
    response = client.post(
        reverse("inbox:bulk_action", args=[desk.pk]),
        {"action": action, "message_ids": str(inbox_message.pk), "value": "unused"},
    )
    inbox_message.refresh_from_db()
    assert response.status_code == 200 and inbox_message.status == status and inbox_message.assigned_to_id is None
