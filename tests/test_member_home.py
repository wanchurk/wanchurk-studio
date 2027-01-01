"""Signed-in home, including the way back from both navigation shells."""

from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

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
        self.metrics = {}
        self.href = None
        self.queue_link = None
        self.pills = {}
        self.switcher = False
        self.buttons = 0
        self.feed(response.content.decode())

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        if tag == "a":
            self.href = attr.get("href")
        if "data-home-metric" in attr:
            self.metrics[attr["data-home-metric"]] = self.href
        if tag == "button":
            url = attr.get("hx-get", "")
            approval = parse_qs(urlsplit(url).query).get("approval_status")
            if approval:
                self.pills[approval[0]] = url
            self.buttons += 1
            if "sidebar-ws-btn" in attr.get("class", "").split():
                self.switcher = True
        if tag == "a" and "data-home-link" in attr:
            assert not self.buttons and attr.get("aria-label")
            self.homes[attr["data-home-link"]] = attr.get("href")

    def handle_data(self, data):
        if self.href and data.strip().startswith(("Full queue", "全部排期")):
            self.queue_link = self.href

    def handle_endtag(self, tag):
        if tag == "a":
            self.href = None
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
    assert reverse("calendar:calendar", args=[current.pk]) in html
    for tab in ("queue", "drafts", "sent"):
        assert reverse("calendar:publish_tab_" + tab, args=[current.pk]) not in html


@pytest.mark.parametrize("entry", ["draft", "scheduled", "published", "failed", "full_queue"])
def test_home_publication_links_open_full_lists(client, user, entry):
    ws = user.workspace_memberships.get().workspace
    post = Post.objects.create(workspace=ws, author=user, scheduled_at=timezone.now() + timedelta(days=1))
    expected = []
    state = "scheduled" if entry == "full_queue" else entry
    for idx, status in enumerate(["draft", "scheduled", "published", "failed", "failed"]):
        account = SocialAccount.objects.create(
            workspace=ws, platform="facebook", account_platform_id=str(idx), account_name=f"Channel {idx}"
        )
        row = PlatformPost.objects.create(post=post, social_account=account, status=status)
        if status == state:
            expected.append(row.pk)
    client.force_login(user)
    home = client.get("/")
    links = Links(home)
    href = links.queue_link if entry == "full_queue" else links.metrics[entry]
    assert href and urlsplit(href).path == reverse("calendar:calendar", args=[ws.pk])
    tab = {"draft": "drafts", "scheduled": "queue"}.get(state, "sent")
    query = parse_qs(urlsplit(href).query)
    assert query["mode"] == ["list"] and query["tab"] == [tab]
    page = client.get(href)
    assert page.status_code == 200 and b"<main" in page.content and b'data-home-link="sidebar"' in page.content
    assert page.context["active_tab"] == tab
    assert {row.pk for row in page.context["platform_posts"]} == set(expected)
    assert page.context[tab + "_count"] == home.context["counts"][state] == len(expected)


@pytest.mark.parametrize("tab", ["drafts", "queue", "sent", "approvals"])
def test_old_publish_bookmark_renders_a_page_but_live_tabs_stay_partial(client, user, tab):
    ws = user.workspace_memberships.get().workspace
    client.force_login(user)
    url = reverse("calendar:publish_tab_" + tab, args=[ws.pk])
    params = {"status": "failed", "tz": "UTC", "tab": "invalid", "mode": "calendar"}
    for headers in (
        {},
        {"HTTP_HX_REQUEST": "true", "HTTP_HX_HISTORY_RESTORE_REQUEST": "true"},
        {"HTTP_HX_REQUEST": "true", "HTTP_HX_BOOSTED": "true"},
    ):
        page = client.get(url, {**params, "_switch_mode": "1"}, **headers)
        assert page.status_code == 200 and b"<main" in page.content and b'rel="stylesheet"' in page.content
        assert page.context["active_tab"] == tab and page.context["mode"] == "list"
        assert page.context["active_filters"]["statuses"] == ["failed"]
        assert b'hx-swap-oob="true"' not in page.content
    fragment = client.get(url, params, HTTP_HX_REQUEST="true")
    assert fragment.status_code == 200 and b"<main" not in fragment.content
    assert b'hx-swap-oob="true"' in fragment.content
    assert "hx-request" in fragment.get("Vary", "").lower()


def test_history_drilldown_paginates_without_hiding_drafts_or_other_filters(client, user):
    ws = user.workspace_memberships.get().workspace
    account = SocialAccount.objects.create(
        workspace=ws, platform="facebook", account_platform_id="main", account_name="Main"
    )
    posts = Post.objects.bulk_create([Post(workspace=ws, author=user) for _ in range(203)])
    PlatformPost.objects.bulk_create(
        [
            PlatformPost(post=post, social_account=account, status=status)
            for post, status in zip(posts, ["failed"] * 201 + ["draft", "published"], strict=True)
        ]
    )
    client.force_login(user)
    href = Links(client.get("/")).metrics["failed"]
    first = client.get(href + "&channel=" + str(account.pk))
    assert first.context["sent_count"] == 201 and first.context["drafts_count"] == 1
    assert len(first.context["platform_posts"]) == 200
    second = client.get(first.context["next_page_url"])
    assert second.context["sent_count"] == 201 and len(second.context["platform_posts"]) == 1
    assert second.context["platform_posts"][0].status == "failed"
    assert parse_qs(urlsplit(second.context["prev_page_url"]).query)["channel"] == [str(account.pk)]
    assert b'data-sent-outcome="failed"' in second.content


@pytest.mark.parametrize(
    ("platform", "status", "payload", "needs_reconnect"),
    [
        ("facebook", 400, {"error": {"code": 190, "error_subcode": 464}}, True),
        ("instagram_login", 400, {"error": {"code": "190"}}, True),
        ("facebook", 403, {"error": {"code": 10}}, False),
        ("facebook", 403, {}, False),
        ("facebook", 403, {"error": "invalid_token"}, True),
        ("facebook", 400, {"error": {"code": []}}, False),
        ("facebook", 401, {}, True),
        ("linkedin_company", 400, {"error": {"code": 190}}, False),
    ],
)
def test_alert_uses_the_persisted_health_result(client, user, platform, status, payload, needs_reconnect):
    from unittest.mock import patch

    from apps.social_accounts.tasks import _check_social_account_health
    from providers.exceptions import APIError

    ws = user.workspace_memberships.get().workspace
    account = SocialAccount.objects.create(
        workspace=ws, platform=platform, account_name="Health target", account_platform_id="check"
    )
    with patch("providers.get_provider") as provider:
        provider.return_value.get_profile.side_effect = APIError("fixture", status_code=status, raw_response=payload)
        _check_social_account_health(str(account.pk))
        provider.return_value.get_profile.assert_called_once()
    account.refresh_from_db()
    assert account.connection_status == "error" and account.last_health_check_at
    client.force_login(user)
    home = client.get("/")
    page = client.get(reverse("social_accounts:list", args=[ws.pk]), {"health": "expired"})
    assert page.status_code == 200 and home.status_code == 200
    assert ("expired" in Links(home).metrics) == needs_reconnect
    assert (b"Health target" in page.content) == needs_reconnect


@pytest.mark.parametrize("method", ["get", "post"])
def test_reconnect_picker_rechecks_current_rights_for_the_grant_workspace(client, user, method):
    ws = Workspace.objects.create(
        organization=user.workspace_memberships.get().workspace.organization, name="Shared team"
    )
    member = WorkspaceMembership.objects.create(user=user, workspace=ws, workspace_role="manager")
    account = expired_account(ws, "team")
    client.force_login(user)
    session = client.session
    session["oauth_page_select"] = {
        "workspace_id": str(ws.pk),
        "platform": "facebook",
        "user_tokens": {},
        "pages": [{"id": "team", "name": "Team page", "can_publish": True, "access_token": "synthetic"}],
    }
    session.save()
    url = reverse("social_accounts:select_account")
    assert client.get(url).status_code == 200
    member.workspace_role = "viewer"
    member.save(update_fields=["workspace_role"])
    reply = getattr(client, method)(url, {"selected_pages": ["team"]})
    assert reply.status_code == 403 and b"Team page" not in reply.content
    account.refresh_from_db()
    assert account.connection_status == "error"


@pytest.mark.parametrize(
    ("lang", "outcome"), [("zh", "published"), ("zh", "failed"), ("en", "published"), ("en", "failed")]
)
def test_publish_time_belongs_to_the_selected_delivery(client, lang, outcome):
    user = User.objects.create_user(name="Clock", email="clock@example.com", tos_accepted_at=timezone.now())
    ws = user.workspace_memberships.get().workspace
    post = Post.objects.create(workspace=ws, author=user, scheduled_at=datetime(2025, 6, 5, 1, 23, tzinfo=UTC))
    for state in ("failed", "published"):
        account = SocialAccount.objects.create(
            workspace=ws, platform="facebook", account_name=state, account_platform_id=state
        )
        PlatformPost.objects.create(
            post=post,
            social_account=account,
            status=state,
            published_at=datetime(2025, 6, 6, 2, 34, tzinfo=UTC) if state == "published" else None,
        )
    client.force_login(user)
    client.cookies["ui_lang"] = lang
    page = client.get(
        reverse("calendar:calendar", args=[ws.pk]), {"mode": "list", "tab": "sent", "outcome": outcome, "tz": "UTC"}
    )
    assert page.status_code == 200
    html = page.content.decode()
    table = html.split("<tbody>", 1)[1].split("</tbody>", 1)[0]
    assert "01:23" not in table, "parent schedule displayed as publication on " + outcome
    assert ("02:34" in table) == (outcome == "published")
    assert ("发布记录" if lang == "zh" else "Publishing history") in html.split('id="tabcount-sent"', 1)[0][-160:]


def test_calendar_navigation_remembers_the_filtered_history_tab(client, user):
    client.force_login(user)
    url = reverse("calendar:calendar", args=[user.last_workspace_id])
    page = client.get(url, {"mode": "calendar", "tab": "sent", "outcome": "failed", "page": "3"})
    params = parse_qs(page.context["publish_nav_filters"])
    assert params.get("tab") == ["sent"] and params.get("outcome") == ["failed"]
    assert "page" not in params


def test_approval_pill_pagination_preserves_failed_history(client, user):
    ws = user.workspace_memberships.get().workspace
    channel = SocialAccount.objects.create(
        workspace=ws, platform="facebook", account_platform_id="one", account_name="Main"
    )
    posts = Post.objects.bulk_create([Post(workspace=ws, author=user) for _ in range(203)])
    PlatformPost.objects.bulk_create(
        [
            PlatformPost(post=post, social_account=channel, status=status)
            for post, status in zip(posts, ["pending_review"] * 201 + ["failed", "published"], strict=True)
        ]
    )
    client.force_login(user)
    params = parse_qs(urlsplit(Links(client.get("/")).metrics["failed"]).query)
    params.update(tab="approvals", channel=str(channel.pk))
    path = reverse("calendar:publish_tab_approvals", args=[ws.pk])
    approvals = client.get(path, params, HTTP_HX_REQUEST="true")
    assert approvals.context["sent_count"] == 1
    filtered = client.get(Links(approvals).pills["pending_review"], HTTP_HX_REQUEST="true")
    assert filtered.context["sent_count"] == 1
    assert filtered.context["pending_review_count"] == 201
    second = client.get(filtered.context["next_page_url"])
    assert second.context["publish_page"].number == 2 and len(second.context["posts"]) == 1
    assert second.context["sent_count"] == 1
    back = parse_qs(second.context["publish_query"])
    assert back["channel"] == [str(channel.pk)] and back["outcome"] == ["failed"]
    back.pop("page")
    back["tab"] = ["sent"]
    history = client.get(reverse("calendar:publish_tab_sent", args=[ws.pk]), back, HTTP_HX_REQUEST="true")
    assert [x.status for x in history.context["platform_posts"]] == ["failed"]
    refreshed = client.get(history["HX-Replace-Url"])
    assert refreshed.context["active_tab"] == "sent" and refreshed.context["sent_count"] == 1
    assert [x.status for x in refreshed.context["platform_posts"]] == ["failed"]


def test_channel_filter_reloads_the_same_history_page(client, user):
    client.force_login(user)
    ws = user.workspace_memberships.get().workspace
    channel = SocialAccount.objects.create(
        workspace=ws, platform="facebook", account_platform_id="profile", account_name="Main"
    )
    params = {"channel": str(channel.pk), "outcome": "failed", "_switch_mode": "1"}
    fragment = client.get(reverse("calendar:publish_tab_sent", args=[ws.pk]), params, HTTP_HX_REQUEST="true")
    target = urlsplit(fragment.get("HX-Replace-Url", ""))
    assert target.path == reverse("calendar:calendar", args=[ws.pk])
    assert parse_qs(target.query) == {
        "mode": ["list"],
        "tab": ["sent"],
        "channel": [str(channel.pk)],
        "outcome": ["failed"],
    }


def expired_account(workspace, code, platform="facebook"):
    from apps.social_accounts.error_messages import RECONNECT_MESSAGE

    return SocialAccount.objects.create(
        workspace=workspace,
        platform=platform,
        account_platform_id=code,
        account_name="Page " + code,
        connection_status="error",
        last_error=RECONNECT_MESSAGE,
    )


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_expired_alert_matches_authorization_sources_not_all_errors(client, user, lang):
    ws = user.workspace_memberships.get().workspace
    outside = Workspace.objects.create(organization=ws.organization, name="Not selected")
    expired_account(outside, "not-here")
    fb = expired_account(ws, "fb")
    ig = expired_account(ws, "ig", "instagram")
    direct = expired_account(ws, "direct", "instagram_login")
    for state in ("connected", "disconnected", "token_expiring", "error"):
        SocialAccount.objects.create(
            workspace=ws,
            platform="facebook",
            account_platform_id=state,
            account_name="Unrelated " + state,
            connection_status=state,
            last_error="Rate limit reached." if state == "error" else fb.last_error,
        )
    client.force_login(user)
    client.cookies["ui_lang"] = lang
    home = client.get("/")
    assert b'data-home-metric="expired">3<' in home.content
    url = reverse("social_accounts:list", args=[ws.id])
    href = Links(home).metrics["expired"]
    assert href == url + "?health=expired"
    page = client.get(href)
    html = page.content.decode()
    assert page.status_code == 200 and page.context["expired_count"] == 3
    assert ("授权已过期" if lang == "zh" else "Expired connections") in html
    assert ("不会自动重发" if lang == "zh" else "not automatically retried") in html
    assert html.count('data-auth-source="facebook"') == 1 and html.count('data-auth-source="instagram_login"') == 1
    assert "Page not-here" not in html and "Unrelated" not in html
    for account in (fb, ig, direct):
        assert reverse("social_accounts:reconnect", args=[ws.pk, account.pk]) in html
    filtered = client.get(href + "&source=facebook").content.decode()
    assert "Page fb<" in filtered and "Page ig<" in filtered and "Page direct<" not in filtered
    assert client.get(href + "&source=unknown-source").status_code == 404
    all_page = client.get(url).content.decode()
    assert "Unrelated connected" in all_page and "?health=expired" in all_page
    assert "7 accounts connected." not in all_page
    assert b"data-expired-empty" in client.get(href + "&source=youtube").content


def test_viewer_does_not_receive_management_alert_or_control(client, user):
    membership = user.workspace_memberships.get()
    account = expired_account(membership.workspace, "restricted")
    membership.workspace_role = "viewer"
    membership.save(update_fields=["workspace_role"])
    client.force_login(user)
    home = client.get("/")
    assert home.status_code == 200 and "expired" not in Links(home).metrics
    assert not home.context.get("expired_count") and b"health=expired" not in home.content
    assert (
        client.get(reverse("social_accounts:list", args=[membership.workspace.pk]) + "?health=expired").status_code
        == 403
    )
    assert (
        client.post(reverse("social_accounts:reconnect", args=[membership.workspace.pk, account.pk])).status_code == 403
    )


def test_grant_refresh_clears_only_one_warning_and_never_reschedules_failure(client, user):
    from background_task.models import Task

    from apps.calendar.models import QueueEntry
    from apps.social_accounts.views import _create_or_update_account
    from providers.types import AccountProfile

    ws = user.workspace_memberships.get().workspace
    target, other = expired_account(ws, "one"), expired_account(ws, "two")
    post = Post.objects.create(workspace=ws, author=user)
    delivery = PlatformPost.objects.create(
        post=post, social_account=target, status="failed", publish_error="Check access"
    )
    client.force_login(user)
    before = client.get("/")
    assert b'data-home-metric="expired">2<' in before.content
    url = Links(before).metrics["expired"]
    pending = set(Task.objects.values_list("pk", flat=True))
    for account, left in [(target, 1), (other, 0)]:
        saved = _create_or_update_account(
            workspace_id=ws.pk,
            platform="facebook",
            profile=AccountProfile(platform_id=account.account_platform_id, name=account.account_name),
            access_token="synthetic",
            messaging_access=False,
        )
        assert saved.pk == account.pk and saved.connection_status == "connected"
        assert not saved.messaging_access and not saved.last_error
        home, page = client.get("/"), client.get(url)
        assert home.context["connected"] == 2 - left and page.context["expired_count"] == left
        assert target.account_name not in page.content.decode()
        if left:
            assert b'data-home-metric="expired">1<' in home.content and other.account_name in page.content.decode()
        else:
            assert b"health=expired" not in home.content and b"data-expired-empty" in page.content
    delivery.refresh_from_db()
    assert delivery.status == "failed" and delivery.publish_error == "Check access" and delivery.scheduled_at is None
    assert not QueueEntry.objects.exists()
    assert not Task.objects.exclude(pk__in=pending).filter(task_name__icontains="publish").exists()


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
    assert "deck_platforms" not in empty.context and "supported_channels" not in empty.context


def test_home_supported_channels_respects_visibility_flags_and_health(client, user):
    from apps.social_accounts.models import PlatformVisibility

    ws = user.workspace_memberships.get().workspace
    PlatformVisibility.objects.update_or_create(platform="pinterest", defaults={"is_visible": False})
    SocialAccount.objects.create(
        workspace=ws,
        platform="instagram",
        account_platform_id="ig-1",
        account_name="IG Main",
        connection_status=SocialAccount.ConnectionStatus.CONNECTED,
    )
    SocialAccount.objects.create(
        workspace=ws,
        platform="instagram_login",
        account_platform_id="ig-2",
        account_name="IG Direct",
        connection_status=SocialAccount.ConnectionStatus.CONNECTED,
    )
    SocialAccount.objects.create(
        workspace=ws,
        platform="youtube",
        account_platform_id="yt-1",
        account_name="YT Short Token",
        connection_status=SocialAccount.ConnectionStatus.CONNECTED,
        token_expires_at=timezone.now() + timedelta(minutes=55),
    )
    SocialAccount.objects.create(
        workspace=ws,
        platform="facebook",
        account_platform_id="fb-exp",
        account_name="FB Expiring",
        connection_status=SocialAccount.ConnectionStatus.TOKEN_EXPIRING,
    )
    SocialAccount.objects.create(
        workspace=ws,
        platform="tiktok",
        account_platform_id="tt-1",
        account_name="TT Err",
        connection_status=SocialAccount.ConnectionStatus.ERROR,
    )

    client.force_login(user)
    response = client.get("/")
    assert response.status_code == 200
    channels = response.context["supported_channels"]
    by_id = {ch["id"]: ch for ch in channels}

    # Hidden or default-closed platforms must never be advertised as active.
    for excluded in ("pinterest", "x", "twitter", "telegram", "line", "shopify_blog"):
        assert excluded not in by_id

    assert list(by_id)[:4] == ["instagram", "tiktok", "youtube", "facebook"]
    assert by_id["instagram"] == {
        "id": "instagram",
        "name": "Instagram",
        "connected": True,
        "accounts": 2,
        "health": "healthy",
    }
    # Auto-refreshing short-lived OAuth tokens stay healthy while CONNECTED; only TOKEN_EXPIRING flags expiring.
    assert by_id["youtube"]["health"] == "healthy" and by_id["youtube"]["connected"] is True
    assert by_id["facebook"]["health"] == "expiring" and by_id["facebook"]["connected"] is False
    assert by_id["tiktok"]["health"] == "error" and by_id["tiktok"]["connected"] is False
    assert by_id["tiktok"]["accounts"] == 0
    assert by_id["threads"] == {
        "id": "threads",
        "name": "Threads",
        "connected": False,
        "accounts": 0,
        "health": "ready",
    }
    # With 0 posts, share_pct falls back proportionally to connected account counts.
    deck_by_id = {c["id"]: c for c in response.context["deck_platforms"]}
    assert deck_by_id["instagram"]["share_pct"] == 66.7
    assert deck_by_id["youtube"]["share_pct"] == 33.3
    assert deck_by_id["tiktok"]["share_pct"] == 0.0
    assert deck_by_id["threads"]["share_pct"] == 0.0


def test_home_deck_platforms_workspace_isolation_and_honest_padding(client, user):
    from datetime import date

    from apps.analytics.models import AccountInsightsSnapshot, PostInsightsSnapshot

    ws = user.workspace_memberships.get().workspace
    other = User.objects.create_user(email="deck-other@example.com", name="Other Owner")
    other_ws = other.workspace_memberships.get().workspace
    other_acc = SocialAccount.objects.create(
        workspace=other_ws,
        platform="youtube",
        account_platform_id="yt-foreign",
        account_name="Foreign YT",
        follower_count=99999,
        analytics_checked_at=timezone.now(),
    )
    AccountInsightsSnapshot.objects.create(
        social_account=other_acc, metric_key="subscribers", date=date(2026, 12, 30), value=99999
    )
    other_pp = PlatformPost.objects.create(
        post=Post.objects.create(workspace=other_ws, author=other),
        social_account=other_acc,
        status=PlatformPost.Status.PUBLISHED,
        published_at=timezone.now(),
    )
    PostInsightsSnapshot.objects.create(
        platform_post=other_pp, metric_key="views", date=date(2026, 12, 30), value=88888
    )

    client.force_login(user)
    response = client.get("/")
    assert response.status_code == 200
    deck = response.context["deck_platforms"]
    assert len(deck) == 6
    assert [c["id"] for c in deck[:4]] == ["instagram", "tiktok", "youtube", "facebook"]
    for card in deck:
        assert card["connected"] is False and card["accounts"] == 0
        assert card["posts_published"] == 0 and card["posts_scheduled"] == 0
        assert card["followers"] is None and card["views"] is None
        assert card["likes"] is None and card["comments"] is None
        assert "shares" not in card and "posts_failed" not in card
        assert card["share_pct"] == 0.0 and card["next_slot_display"] is None
    assert ws.pk == response.context["request"].workspace.pk


def test_home_deck_platforms_card11_honesty_latest_snapshot_and_normalization(client, user):
    from datetime import date

    from apps.analytics.models import AccountInsightsSnapshot, PostInsightsSnapshot

    ws = user.workspace_memberships.get().workspace
    ws.timezone = "UTC"
    ws.save(update_fields=["timezone"])
    now = timezone.now()
    d1, d2 = date(2026, 12, 29), date(2026, 12, 30)

    # Instagram + Instagram Login normalize into one "instagram" card.
    ig1 = SocialAccount.objects.create(
        workspace=ws, platform="instagram", account_platform_id="ig-a", account_name="IG A", follower_count=1000
    )
    ig2 = SocialAccount.objects.create(
        workspace=ws, platform="instagram_login", account_platform_id="ig-b", account_name="IG B", follower_count=0
    )
    # Multi-day account follower snapshots: latest day (500) wins, never sum 300+500.
    AccountInsightsSnapshot.objects.create(social_account=ig2, metric_key="followers", date=d1, value=300)
    AccountInsightsSnapshot.objects.create(social_account=ig2, metric_key="followers", date=d2, value=500)

    slot_early = (now + timedelta(hours=3)).replace(second=0, microsecond=0)
    slot_late = (now + timedelta(hours=8)).replace(second=0, microsecond=0)
    p1 = Post.objects.create(workspace=ws, author=user)
    pp_ig1 = PlatformPost.objects.create(
        post=p1, social_account=ig1, status=PlatformPost.Status.PUBLISHED, published_at=now
    )
    pp_ig2_pub = PlatformPost.objects.create(
        post=Post.objects.create(workspace=ws, author=user),
        social_account=ig2,
        status=PlatformPost.Status.PUBLISHED,
        published_at=now - timedelta(days=10),
    )
    pp_ig2_sched = PlatformPost.objects.create(
        post=p1, social_account=ig2, status=PlatformPost.Status.SCHEDULED, scheduled_at=slot_early
    )
    PlatformPost.objects.create(
        post=Post.objects.create(workspace=ws, author=user),
        social_account=ig1,
        status=PlatformPost.Status.SCHEDULED,
        scheduled_at=slot_late,
    )
    # Cumulative multi-day snapshots + views/reach & likes/saves on published posts; scheduled snapshot excluded!
    for pp, key, day, val in (
        (pp_ig1, "views", d1, 100),
        (pp_ig1, "views", d2, 240),
        (pp_ig1, "reach", d2, 200),
        (pp_ig1, "likes", d2, 18),
        (pp_ig1, "saves", d2, 9),
        (pp_ig2_pub, "views", d2, 60),
        (pp_ig2_pub, "comments", d2, 4),
        (pp_ig2_sched, "views", d2, 9999),
    ):
        PostInsightsSnapshot.objects.create(platform_post=pp, metric_key=key, date=day, value=val)

    # Single-channel YouTube: measured explicit 0 views (must be 0, NOT None); follower_count=0 is unverified (None).
    yt = SocialAccount.objects.create(
        workspace=ws, platform="youtube", account_platform_id="yt-zero", account_name="YT Zero", follower_count=0
    )
    pp_yt = PlatformPost.objects.create(
        post=p1, social_account=yt, status=PlatformPost.Status.PUBLISHED, published_at=now
    )
    PostInsightsSnapshot.objects.create(platform_post=pp_yt, metric_key="views", date=d2, value=0)

    # Bluesky: platform has no views API and unchecked followers -> views=None, followers=None, likes=7.
    bsky = SocialAccount.objects.create(
        workspace=ws, platform="bluesky", account_platform_id="bs-1", account_name="Bluesky", follower_count=0
    )
    pp_bsky = PlatformPost.objects.create(
        post=p1, social_account=bsky, status=PlatformPost.Status.PUBLISHED, published_at=now
    )
    for key, val in (("views", 99), ("likes", 7)):
        PostInsightsSnapshot.objects.create(platform_post=pp_bsky, metric_key=key, date=d2, value=val)

    # WordPress: never exposes followers or views even when connected.
    SocialAccount.objects.create(
        workspace=ws,
        platform="wordpress",
        account_platform_id="wp-1",
        account_name="WP Blog",
        follower_count=50,
        analytics_checked_at=now,
    )

    client.force_login(user)
    response = client.get("/")
    assert response.status_code == 200
    deck = response.context["deck_platforms"]
    by_id = {c["id"]: c for c in deck}

    # Connected order by first-party volume: instagram (4) > youtube (1) > bluesky (1) > wordpress (0)
    assert [c["id"] for c in deck[:4]] == ["instagram", "youtube", "bluesky", "wordpress"]

    ig = by_id["instagram"]
    assert ig["accounts"] == 2 and ig["connected"] is True and ig["followers"] == 1500
    assert ig["followers_fmt"] == "1,500"
    assert ig["views"] == 300 and ig["views_fmt"] == "300"  # 9999 from SCHEDULED post excluded
    assert ig["likes"] == 18 and ig["comments"] == 4
    assert ig["posts_published"] == 2 and ig["posts_scheduled"] == 2
    assert "shares" not in ig and "posts_failed" not in ig
    # First-party share_pct: 4 / (4 + 1 + 1) = 66.7%
    assert ig["share_pct"] == 66.7
    assert ig["next_slot_display"] == slot_early.astimezone(UTC).strftime("%m-%d %H:%M")

    # Period consistency: ?period=today excludes pp_ig2_pub (published 10 days ago)
    today_by_id = {c["id"]: c for c in client.get("/?period=today").context["deck_platforms"]}
    assert today_by_id["instagram"]["views"] == 240 and today_by_id["instagram"]["comments"] is None

    yt_card = by_id["youtube"]
    assert yt_card["views"] == 0 and yt_card["views"] is not None and yt_card["views_fmt"] == "0"
    assert yt_card["followers"] is None and yt_card["followers_fmt"] is None
    assert yt_card["likes"] is None and yt_card["comments"] is None
    assert yt_card["share_pct"] == 16.7

    bsky_card = by_id["bluesky"]
    assert bsky_card["views"] is None and bsky_card["followers"] is None
    assert bsky_card["likes"] == 7 and bsky_card["comments"] is None

    wp_card = by_id["wordpress"]
    assert wp_card["views"] is None and wp_card["followers"] is None


def test_home_youtube_followers_uses_channel_total_not_daily_subscribers_gained_snapshot(client, user):
    from datetime import date

    from apps.analytics.models import AccountInsightsSnapshot

    ws = user.workspace_memberships.get().workspace
    yt = SocialAccount.objects.create(
        workspace=ws,
        platform="youtube",
        account_platform_id="yt-subs-total",
        account_name="YT Total",
        follower_count=128400,
    )
    # YouTube Analytics writes daily subscribersGained under metric_key="subscribers"; never treat it as total!
    AccountInsightsSnapshot.objects.create(
        social_account=yt,
        metric_key="subscribers",
        date=date(2026, 12, 30),
        raw={"source": "youtube_analytics"},
        value=3.0,
    )
    client.force_login(user)
    yt_card = {c["id"]: c for c in client.get("/").context["deck_platforms"]}["youtube"]
    assert yt_card["followers"] == 128400
    assert yt_card["followers_fmt"] == "128.4K"


def test_home_does_not_sum_per_post_reach_into_views(client, user):
    from datetime import date

    from apps.analytics.models import PostInsightsSnapshot

    ws = user.workspace_memberships.get().workspace
    now = timezone.now()
    ig = SocialAccount.objects.create(
        workspace=ws, platform="instagram", account_platform_id="ig-reach", account_name="IG Reach"
    )
    pp1 = PlatformPost.objects.create(
        post=Post.objects.create(workspace=ws, author=user),
        social_account=ig,
        status=PlatformPost.Status.PUBLISHED,
        published_at=now,
    )
    pp2 = PlatformPost.objects.create(
        post=Post.objects.create(workspace=ws, author=user),
        social_account=ig,
        status=PlatformPost.Status.PUBLISHED,
        published_at=now,
    )
    PostInsightsSnapshot.objects.create(platform_post=pp1, metric_key="reach", date=date(2026, 12, 30), value=400)
    PostInsightsSnapshot.objects.create(platform_post=pp2, metric_key="reach", date=date(2026, 12, 30), value=600)

    client.force_login(user)
    card_reach_only = {c["id"]: c for c in client.get("/").context["deck_platforms"]}["instagram"]
    assert card_reach_only["views"] is None

    # Views on Instagram and impressions on Pinterest ARE summable across posts.
    PostInsightsSnapshot.objects.create(platform_post=pp1, metric_key="views", date=date(2026, 12, 30), value=120)
    PostInsightsSnapshot.objects.create(platform_post=pp2, metric_key="views", date=date(2026, 12, 30), value=80)
    pin = SocialAccount.objects.create(
        workspace=ws, platform="pinterest", account_platform_id="pin-imp", account_name="Pin Imp"
    )
    for val in (150, 50):
        pp_pin = PlatformPost.objects.create(
            post=Post.objects.create(workspace=ws, author=user),
            social_account=pin,
            status=PlatformPost.Status.PUBLISHED,
            published_at=now,
        )
        PostInsightsSnapshot.objects.create(
            platform_post=pp_pin, metric_key="impressions", date=date(2026, 12, 30), value=val
        )
    by_id = {c["id"]: c for c in client.get("/").context["deck_platforms"]}
    assert by_id["instagram"]["views"] == 200 and by_id["pinterest"]["views"] == 200


def test_home_empty_deck_hides_bottom_donut_and_detail_but_keeps_queue(client, user):
    from apps.social_accounts.models import PlatformVisibility

    ws = user.workspace_memberships.get().workspace
    for p, _ in PlatformVisibility.visible_choices(ws.organization_id):
        PlatformVisibility.objects.update_or_create(platform=p, defaults={"is_visible": False})
    client.force_login(user)
    resp = client.get("/")
    assert resp.status_code == 200
    assert resp.context["deck_platforms"] == []
    html = resp.content.decode("utf-8")
    assert "overview-bottom is-single" in html
    assert 'id="ov-donut-svg"' not in html
    assert 'id="ov-detail-triplet"' not in html
    assert 'id="home-queue"' in html


def test_home_hides_analytics_snapshots_without_view_analytics_permission(client, user):
    from datetime import date

    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from apps.analytics.models import AccountInsightsSnapshot, PostInsightsSnapshot

    membership = user.workspace_memberships.get()
    ws = membership.workspace
    acc = SocialAccount.objects.create(
        workspace=ws, platform="youtube", account_platform_id="yt-rbac", account_name="YT RBAC", follower_count=12000
    )
    pp = PlatformPost.objects.create(
        post=Post.objects.create(workspace=ws, author=user),
        social_account=acc,
        status=PlatformPost.Status.PUBLISHED,
        published_at=timezone.now(),
    )
    for k, v in (("views", 5000), ("likes", 200), ("comments", 30)):
        PostInsightsSnapshot.objects.create(platform_post=pp, metric_key=k, date=date(2026, 12, 30), value=v)

    membership.workspace_role = WorkspaceMembership.WorkspaceRole.CONTRIBUTOR
    membership.save(update_fields=["workspace_role"])
    assert not membership.effective_permissions.get("view_analytics")

    client.force_login(user)
    with CaptureQueriesContext(connection) as ctx:
        resp = client.get("/")
    assert resp.status_code == 200
    yt = {c["id"]: c for c in resp.context["deck_platforms"]}["youtube"]
    assert yt["followers"] is None and yt["views"] is None
    assert yt["likes"] is None and yt["comments"] is None
    sql_blob = " ".join(q["sql"] for q in ctx)
    assert PostInsightsSnapshot._meta.db_table not in sql_blob
    assert AccountInsightsSnapshot._meta.db_table not in sql_blob


def test_home_respects_analytics_platform_config_toggle(client, user):
    from datetime import date

    from apps.analytics.models import AccountInsightsSnapshot, PostInsightsSnapshot
    from apps.social_accounts.models import AnalyticsPlatformConfig

    ws = user.workspace_memberships.get().workspace
    now = timezone.now()
    ig = SocialAccount.objects.create(
        workspace=ws, platform="instagram", account_platform_id="ig-cfg", account_name="IG Cfg", follower_count=5000
    )
    yt = SocialAccount.objects.create(
        workspace=ws, platform="youtube", account_platform_id="yt-cfg", account_name="YT Cfg", follower_count=3000
    )
    tt = SocialAccount.objects.create(
        workspace=ws, platform="tiktok", account_platform_id="tt-cfg", account_name="TT Cfg", follower_count=9000
    )
    for acc, val in ((ig, 5000), (yt, 3000), (tt, 9000)):
        AccountInsightsSnapshot.objects.create(
            social_account=acc, metric_key="followers", date=date(2026, 12, 30), value=val
        )
        pp = PlatformPost.objects.create(
            post=Post.objects.create(workspace=ws, author=user),
            social_account=acc,
            status=PlatformPost.Status.PUBLISHED,
            published_at=now,
        )
        PostInsightsSnapshot.objects.create(platform_post=pp, metric_key="views", date=date(2026, 12, 30), value=val)
        PostInsightsSnapshot.objects.create(platform_post=pp, metric_key="likes", date=date(2026, 12, 30), value=40)

    AnalyticsPlatformConfig.objects.update_or_create(platform="instagram", defaults={"is_enabled": False})
    client.force_login(user)
    by_id = {c["id"]: c for c in client.get("/").context["deck_platforms"]}
    assert by_id["instagram"]["views"] is None and by_id["instagram"]["likes"] is None
    assert by_id["instagram"]["followers"] is None
    assert by_id["youtube"]["views"] == 3000 and by_id["youtube"]["followers"] == 3000
    # TikTok follower total requires account_stats_enabled + active stats grant + TIKTOK_TOTALS_SOURCE snapshot
    assert by_id["tiktok"]["followers"] is None and by_id["tiktok"]["views"] == 9000

    # Re-enable IG but mark reconnect/expired token -> still suppressed per profile.py::metrics_notice
    AnalyticsPlatformConfig.objects.update_or_create(platform="instagram", defaults={"is_enabled": True})
    ig.analytics_needs_reconnect = True
    ig.save(update_fields=["analytics_needs_reconnect"])
    by_id2 = {c["id"]: c for c in client.get("/").context["deck_platforms"]}
    assert by_id2["instagram"]["views"] is None and by_id2["instagram"]["followers"] is None


def test_home_never_blends_youtube_into_share_pct_or_sums_multiple_youtube_channels(client, user):
    from datetime import date

    from apps.analytics.models import PostInsightsSnapshot

    ws = user.workspace_memberships.get().workspace
    now = timezone.now()
    yt1 = SocialAccount.objects.create(
        workspace=ws, platform="youtube", account_platform_id="yt-1", account_name="YT 1", follower_count=40000
    )
    ig = SocialAccount.objects.create(
        workspace=ws, platform="instagram", account_platform_id="ig-1", account_name="IG 1", follower_count=10000
    )
    pp_yt = PlatformPost.objects.create(
        post=Post.objects.create(workspace=ws, author=user),
        social_account=yt1,
        status=PlatformPost.Status.PUBLISHED,
        published_at=now,
    )
    PlatformPost.objects.create(
        post=Post.objects.create(workspace=ws, author=user),
        social_account=ig,
        status=PlatformPost.Status.PUBLISHED,
        published_at=now,
    )
    snap = PostInsightsSnapshot.objects.create(
        platform_post=pp_yt, metric_key="views", date=date(2026, 12, 30), value=0
    )

    client.force_login(user)
    before = {c["id"]: c for c in client.get("/").context["deck_platforms"]}
    assert before["youtube"]["share_pct"] == 50.0 and before["instagram"]["share_pct"] == 50.0
    assert before["youtube"]["views"] == 0 and before["youtube"]["followers"] == 40000

    # Changing YouTube views from 0 to 1,000,000 MUST NOT change cross-platform share_pct!
    snap.value = 1_000_000
    snap.save(update_fields=["value"])
    after = {c["id"]: c for c in client.get("/").context["deck_platforms"]}
    assert after["youtube"]["share_pct"] == 50.0 and after["instagram"]["share_pct"] == 50.0
    assert after["youtube"]["views"] == 1_000_000

    # Adding a 2nd connected YouTube channel suppresses summed YouTube API metrics (Policy III.E.4).
    SocialAccount.objects.create(
        workspace=ws, platform="youtube", account_platform_id="yt-2", account_name="YT 2", follower_count=20000
    )
    multi = {c["id"]: c for c in client.get("/").context["deck_platforms"]}["youtube"]
    assert multi["accounts"] == 2
    assert multi["followers"] is None and multi["views"] is None
    assert multi["likes"] is None and multi["comments"] is None


def test_home_distinguishes_error_from_expiring_channel_health(client, user):
    ws = user.workspace_memberships.get().workspace
    SocialAccount.objects.create(
        workspace=ws,
        platform="instagram",
        account_platform_id="ig-err",
        account_name="IG Err",
        connection_status=SocialAccount.ConnectionStatus.ERROR,
    )
    SocialAccount.objects.create(
        workspace=ws,
        platform="tiktok",
        account_platform_id="tt-exp",
        account_name="TT Exp",
        connection_status=SocialAccount.ConnectionStatus.TOKEN_EXPIRING,
    )
    client.force_login(user)
    resp = client.get("/")
    assert resp.status_code == 200
    by_ch = {ch["id"]: ch for ch in resp.context["supported_channels"]}
    by_deck = {c["id"]: c for c in resp.context["deck_platforms"]}
    assert by_ch["instagram"]["health"] == by_deck["instagram"]["health"] == "error"
    assert by_ch["tiktok"]["health"] == by_deck["tiktok"]["health"] == "expiring"
    html = resp.content.decode("utf-8")
    assert "ch-matrix-dot is-error" in html and "ch-matrix-dot is-expiring" in html


def test_home_deck_query_count_is_bounded_without_n_plus_1(client, user):
    from datetime import date

    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from apps.analytics.models import AccountInsightsSnapshot, PostInsightsSnapshot

    ws = user.workspace_memberships.get().workspace
    d1, d2 = date(2026, 12, 29), date(2026, 12, 30)
    client.force_login(user)

    # Seed baseline with 1 Instagram + 1 TikTok account & 1 post + snapshots so both O(1) paths run.
    first_acc = SocialAccount.objects.create(
        workspace=ws, platform="instagram", account_platform_id="q-0", account_name="IG 0", follower_count=10
    )
    tt_acc = SocialAccount.objects.create(
        workspace=ws, platform="tiktok", account_platform_id="q-tt", account_name="TT 0", follower_count=20
    )
    AccountInsightsSnapshot.objects.create(social_account=first_acc, metric_key="followers", date=d2, value=10)
    first_pp = PlatformPost.objects.create(
        post=Post.objects.create(workspace=ws, author=user),
        social_account=first_acc,
        status=PlatformPost.Status.PUBLISHED,
        published_at=timezone.now(),
    )
    PostInsightsSnapshot.objects.create(platform_post=first_pp, metric_key="views", date=d2, value=10)
    with CaptureQueriesContext(connection) as small_ctx:
        assert client.get("/").status_code == 200

    # Scale to 11 accounts & 20 posts with multi-day snapshots.
    platforms = (
        "youtube",
        "instagram",
        "instagram_login",
        "tiktok",
        "facebook",
        "threads",
        "pinterest",
        "bluesky",
        "mastodon",
        "youtube",
    )
    accounts = [first_acc, tt_acc]
    for idx in range(1, 10):
        acc = SocialAccount.objects.create(
            workspace=ws,
            platform=platforms[idx],
            account_platform_id=f"q-{idx}",
            account_name=f"Channel {idx}",
            follower_count=idx * 100,
        )
        AccountInsightsSnapshot.objects.create(social_account=acc, metric_key="followers", date=d2, value=idx * 100)
        accounts.append(acc)

    for idx in range(1, 20):
        p = Post.objects.create(workspace=ws, author=user, scheduled_at=timezone.now() + timedelta(hours=idx))
        pp = PlatformPost.objects.create(
            post=p,
            social_account=accounts[idx % len(accounts)],
            status=PlatformPost.Status.PUBLISHED if idx % 2 == 0 else PlatformPost.Status.SCHEDULED,
            published_at=timezone.now() if idx % 2 == 0 else None,
        )
        PostInsightsSnapshot.objects.create(platform_post=pp, metric_key="views", date=d1, value=idx)
        PostInsightsSnapshot.objects.create(platform_post=pp, metric_key="views", date=d2, value=idx * 2)

    with CaptureQueriesContext(connection) as large_ctx:
        reply = client.get("/")
        assert reply.status_code == 200

    assert len(reply.context["deck_platforms"]) >= 8
    # Query count must stay O(1) as accounts (2 -> 11) and posts (1 -> 20) grow.
    assert len(large_ctx) == len(small_ctx) <= 36
    from apps.accounts.home import home_context

    with CaptureQueriesContext(connection) as home_only_ctx:
        home_data = home_context(reply.context["request"])
        list(home_data["upcoming"])
    assert len(home_only_ctx) <= 10
