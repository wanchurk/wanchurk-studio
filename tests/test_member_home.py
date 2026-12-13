"""Signed-in home, including the way back from both navigation shells."""

from datetime import timedelta
from html.parser import HTMLParser

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.composer.models import PlatformPost, Post
from apps.members.models import WorkspaceMembership
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace

pytestmark = pytest.mark.django_db


class Links(HTMLParser):
    def __init__(self, response):
        super().__init__()
        self.homes = {}
        self.switcher = False
        self.buttons = 0
        self.feed(response.content.decode())

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        if tag == "button":
            self.buttons += 1
            if "sidebar-ws-btn" in attr.get("class", "").split():
                self.switcher = True
        if tag == "a" and "data-home-link" in attr:
            assert not self.buttons and attr.get("aria-label")
            self.homes[attr["data-home-link"]] = attr.get("href")

    def handle_endtag(self, tag):
        if tag == "button":
            self.buttons -= 1


def test_home_requires_sign_in_and_preserves_the_destination(client):
    reply = client.get("/")
    assert reply.status_code == 302 and reply.url == "/accounts/login/?next=/"


@pytest.mark.parametrize(("lang", "label"), [("en", "My home"), ("zh", "我的主页")])
def test_home_is_personal_and_not_a_redirect(client, user, lang, label):
    client.force_login(user)
    client.cookies["ui_lang"] = lang
    response = client.get("/")
    assert response.status_code == 200
    body = response.content.decode()
    assert "data-member-home" in body and label in body
    assert user.display_name in body and user.email in body
    assert user.created_at.strftime("%Y-%m-%d") in body
    assert "no-store" in response["Cache-Control"] and "private" in response["Cache-Control"]
    assert 'hx-history="false"' in body and 'href="/accounts/settings/"' in body
    assert 'href="/operations/"' not in body
    assert client.post("/").status_code == 405


def test_workspace_icons_link_home_independently_of_switcher(client, user):
    client.force_login(user)
    page = client.get(reverse("calendar:calendar", args=[user.last_workspace_id]))
    assert page.status_code == 200
    links = Links(page)
    assert links.switcher
    assert links.homes["sidebar"] == links.homes["compact"] == links.homes["navigation"] == "/"


def test_console_logo_goes_to_a_customer_home_without_a_console_link(client, user):
    user.is_staff = user.is_superuser = True
    user.save(update_fields=["is_staff", "is_superuser"])
    client.force_login(user)
    page = client.get("/operations/")
    assert page.status_code == 200 and Links(page).homes["operations"] == "/"
    home = client.get("/")
    assert home.status_code == 200 and b"data-member-home" in home.content
    assert b"/operations/" not in home.content and b"data-operations-console" not in home.content
    assert b'data-member-nav="referrals"' in home.content


def test_counts_follow_the_active_workspace_and_account_not_the_parent(client, user):
    current = user.workspace_memberships.get().workspace
    other = User.objects.create_user(email="unrelated@example.com", name="Invisible person")
    private = other.workspace_memberships.get().workspace
    private.name = "Invisible workspace"
    private.save(update_fields=["name"])
    post = Post.objects.create(workspace=current, author=user, scheduled_at=timezone.now() + timedelta(hours=4))
    for idx, state in enumerate(["scheduled", "scheduled", "published", "draft", "failed"]):
        account = SocialAccount.objects.create(
            workspace=current,
            platform="facebook",
            account_platform_id=str(idx),
            account_name=f"Channel {idx}",
            connection_status="connected" if idx < 3 else "disconnected",
        )
        PlatformPost.objects.create(post=post, social_account=account, status=state)
    stranger = SocialAccount.objects.create(
        workspace=private, platform="facebook", account_platform_id="unrelated", account_name="Private channel"
    )
    PlatformPost.objects.create(
        post=Post.objects.create(workspace=private, author=other), social_account=stranger, status="scheduled"
    )
    client.force_login(user)
    response = client.get("/", {"workspace_id": private.pk, "user_id": other.pk})
    assert response.status_code == 200
    html = response.content.decode()
    for forbidden in (other.email, other.name, private.name, str(private.pk), stranger.account_name):
        assert forbidden not in html
    for metric, count in [("connected", 3), ("scheduled", 2), ("draft", 1), ("published", 1), ("failed", 1)]:
        assert f'data-home-metric="{metric}">{count}</' in html
    assert response.context["upcoming"][0].effective_at == post.scheduled_at
    for page in ["calendar", "publish_tab_queue", "publish_tab_drafts", "publish_tab_sent"]:
        assert reverse("calendar:" + page, args=[current.pk]) in html


def test_stale_workspace_falls_back_only_to_an_active_membership(client, user):
    before = user.workspace_memberships.get().workspace
    before.name = "Old retired team"
    before.is_archived = True
    before.save(update_fields=["name", "is_archived"])
    current = Workspace.objects.create(organization=before.organization, name="Private work")
    link = WorkspaceMembership.objects.create(user=user, workspace=current, workspace_role="viewer")
    client.force_login(user)
    response = client.get("/")
    assert response.status_code == 200 and response.context["request"].workspace.pk == current.pk
    html = response.content.decode()
    assert "Private work" in html and "Old retired team" not in html
    assert reverse("social_accounts:list", args=[current.pk]) not in html
    assert "data-home-billing" not in html
    link.delete()
    empty = client.get("/")
    assert empty.status_code == 200 and empty.context["request"].workspace is None
    assert user.email in empty.content.decode() and b"Private work" not in empty.content
    assert b"data-home-empty" in empty.content
