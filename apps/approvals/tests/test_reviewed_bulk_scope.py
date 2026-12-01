"""Publishing Approvals must act on the bundle the reviewer actually saw."""

from html.parser import HTMLParser
from types import SimpleNamespace

import pytest
from background_task.models import Task
from django.core import mail
from django.urls import reverse

from apps.accounts.models import User
from apps.approvals import services
from apps.approvals.models import ApprovalAction, ApprovalReminder
from apps.calendar.models import QueueEntry
from apps.composer.models import PlatformPost, Post
from apps.members.models import WorkspaceMembership
from apps.notifications.models import Notification, NotificationDelivery
from apps.publisher.models import PublishLog
from apps.social_accounts.models import SocialAccount


class Controls(HTMLParser):
    def __init__(self, response):
        super().__init__()
        assert response.status_code == 200
        self.elements = []
        self.feed(response.content.decode())

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))

    def picks(self):
        return {a["value"] for _, a in self.elements if a.get("x-model") == "selectedPosts"}

    def payload(self, *posts):
        ids = [str(post.pk) for post in posts]
        assert set(ids) <= self.picks()
        # A pre-fix page submits only post_ids; exercise that too rather than
        # stopping at a missing markup attribute before reaching the real write.
        proofs = [
            a["value"]
            for _, a in self.elements
            if a.get("name") == "reviewed_bundle" and a.get("value", "").partition(":")[0] in ids
        ]
        return {"post_ids": ids, "reviewed_bundle": proofs} if proofs else {"post_ids": ids}


@pytest.fixture
def desk(user, client):
    ws = WorkspaceMembership.objects.get(user=user).workspace
    author = User.objects.create_user(email="scope-author@example.com")
    WorkspaceMembership.objects.create(workspace=ws, user=author, workspace_role="contributor")
    a, b = SocialAccount.objects.bulk_create(
        [
            SocialAccount(workspace=ws, platform="bluesky", account_name="A", account_platform_id="scope-a"),
            SocialAccount(workspace=ws, platform="mastodon", account_name="B", account_platform_id="scope-b"),
        ]
    )

    def child(account, status, post=None):
        post = post or Post.objects.create(
            workspace=ws, author=author, title="Review fixture", caption="Synthetic body"
        )
        return PlatformPost.objects.create(post=post, social_account=account, status=status)

    a1, a2 = child(a, "pending_review"), child(a, "pending_review")
    b2 = child(b, "draft", a2.post)
    client.force_login(user)
    return SimpleNamespace(
        user=user,
        author=author,
        ws=ws,
        a=a,
        b=b,
        a1=a1,
        a2=a2,
        b2=b2,
        child=child,
        page=reverse("calendar:calendar", args=[ws.pk]),
        bulk=reverse("approvals:bulk_action", args=[ws.pk]),
    )


def effects():
    return {
        "states": list(PlatformPost.objects.order_by("pk").values_list("pk", "status", "scheduled_at", "updated_at")),
        "audits": ApprovalAction.objects.count(),
        "reminders": ApprovalReminder.objects.count(),
        "notifications": Notification.objects.count(),
        "deliveries": NotificationDelivery.objects.count(),
        "mail": len(mail.outbox),
        "tasks": Task.objects.count(),
        "queue": QueueEntry.objects.count(),
        "publish_logs": PublishLog.objects.count(),
    }


def review(client, d, **filters):
    return Controls(
        client.get(
            d.page,
            {
                "mode": "list",
                "tab": "approvals",
                "channel": str(d.a.pk),
                "approval_status": "pending_review",
                **filters,
            },
        )
    )


@pytest.mark.django_db
@pytest.mark.parametrize("action", ["approve", "reject"])
def test_newly_pending_sibling_refuses_whole_reviewed_selection(client, desk, action):
    d = desk
    shown = review(client, d)
    payload = shown.payload(d.a1.post, d.a2.post)
    # Another contributor submits B on the second selected parent, after the GET.
    services.submit_for_review(d.b2, d.author, d.ws)
    before = effects()
    response = client.post(
        d.bulk,
        {**payload, "action": action, "comment": "Synthetic feedback"},
        HTTP_HX_REQUEST="true",
        HTTP_HX_CURRENT_URL="http://testserver" + d.page,
    )
    after = effects()
    assert (response.status_code, {k for k in before if before[k] != after[k]}) == (409, set())
    assert review(client, d).picks() == {str(d.a1.post_id)}
