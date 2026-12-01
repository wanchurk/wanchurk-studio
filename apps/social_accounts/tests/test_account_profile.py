"""Read-only, workspace-scoped social account profile, as rendered to a member."""

from datetime import timedelta
from html import escape
from uuid import UUID

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.analytics.models import AccountInsightsSnapshot, PostInsightsSnapshot
from apps.analytics.tiktok_access import record_token_scopes
from apps.composer.models import PlatformPost, Post
from apps.members.models import CustomRole, WorkspaceMembership
from apps.social_accounts.models import AnalyticsPlatformConfig, SocialAccount
from apps.workspaces.models import Workspace
from providers.types import OAuthTokens


@pytest.fixture
def workspace(client, org_owner, organization):
    ws = Workspace.objects.create(name="Profile workspace", organization=organization)
    WorkspaceMembership.objects.create(user=org_owner, workspace=ws, workspace_role="manager")
    client.force_login(org_owner)
    return ws


def account_in(workspace, native_id, platform="instagram_login", **fields):
    return SocialAccount.objects.create(
        workspace=workspace, platform=platform, account_platform_id=native_id, account_name=native_id, **fields
    )


def publication(account, title, *, workspace=None, status=PlatformPost.Status.PUBLISHED, **fields):
    post = Post.objects.create(workspace=workspace or account.workspace, title=title)
    return PlatformPost.objects.create(post=post, social_account=account, status=status, **fields)


def detail(account, workspace=None):
    return reverse("social_accounts:detail", args=[workspace.pk if workspace else account.workspace_id, account.pk])


def metric(html, key):
    start = f'data-profile-metric="{key}"'
    assert start in html, f"Missing metric: {key}"
    return html.split(start, 1)[1].split("</div>", 1)[0]


def snapshot(account, key, value, *, captured_at=None, **fields):
    stamp = captured_at or timezone.now()
    row = AccountInsightsSnapshot.objects.create(
        social_account=account, metric_key=key, value=value, date=stamp.date(), **fields
    )
    AccountInsightsSnapshot.objects.filter(pk=row.pk).update(captured_at=stamp)


def test_history_uses_only_published_variants_for_selected_account_and_workspace(client, workspace, user):
    other = Workspace.objects.create(name="Second workspace", organization=workspace.organization)
    WorkspaceMembership.objects.create(user=user, workspace=other, workspace_role="manager")
    selected = account_in(workspace, "same-native-account")
    sibling = account_in(workspace, "sibling")
    foreign = account_in(other, "same-native-account")
    when = timezone.now()
    owned = publication(selected, "Base headline", published_at=when, platform_specific_title="Selected headline")
    PlatformPost.objects.create(
        post=owned.post,
        social_account=sibling,
        status="published",
        published_at=when,
        platform_specific_title="Sibling override",
    )
    hidden = ["Base headline", "Sibling override", "Other workspace title", "Crossed relation"]
    publication(foreign, hidden[-2], published_at=when)
    # A bad parent workspace FK must not expose another workspace's content, even for a member of both.
    publication(selected, hidden[-1], workspace=other, published_at=when)
    for state in ("draft", "scheduled", "failed", "publishing", "on_hold"):
        title = f"Hidden {state} variant"
        publication(selected, title, status=state, published_at=when)
        hidden.append(title)

    html = client.get(detail(selected)).content.decode()
    assert "Selected headline" in html
    assert not [label for label in hidden if label in html]
    assert client.get(detail(selected, other)).status_code == 404


def test_pages_follow_publication_time_stable_ties_and_unknown_time_last(client, workspace):
    account = account_in(workspace, "paged")
    now = timezone.now()
    # Reverse creation order; put a tie across the ten-row page boundary.
    for n in range(12, 0, -1):
        days = 10 if n == 11 else max(n, 3)
        publication(account, f"Article [{n}]", published_at=now - timedelta(days=days), id=UUID(int=n))
    publication(account, "Published without timestamp", published_at=None)
    publication(account, "Future timestamp", published_at=now + timedelta(days=3))
    first = client.get(detail(account)).content.decode()
    assert 'href="?page=2#published-posts"' in first
    second = client.get(detail(account), {"page": 2}).content.decode()
    assert 'href="?page=1#published-posts"' in second
    assert [n for n in range(1, 13) if f"Article [{n}]" in first] == [*range(1, 10), 11]
    assert (
        first.index("Article [3]")
        < first.index("Article [2]")
        < first.index("Article [1]")
        < first.index("Article [4]")
    )
    assert second.index("Article [10]") < second.index("Article [12]") < second.index("Published without timestamp")
    assert "Publication time not recorded" in second and "Published without timestamp" not in first
    assert "Future timestamp" not in first + second
    assert "Article [3]" in client.get(detail(account), {"page": "bad"}).content.decode()


@pytest.mark.parametrize(
    "platform, field, public, restricted",
    [
        (
            "tiktok",
            "privacy_level",
            "PUBLIC_TO_EVERYONE",
            ["SELF_ONLY", "MUTUAL_FOLLOW_FRIENDS", "FOLLOWER_OF_CREATOR"],
        ),
        ("youtube", "privacy_status", "public", ["private", "unlisted"]),
        ("mastodon", "visibility", "public", ["private", "direct", "unlisted"]),
    ],
)
def test_recorded_nonpublic_audiences_never_reach_history_or_pagination(
    client, workspace, platform, field, public, restricted
):
    account = account_in(workspace, "visibility-check", platform=platform)
    now = timezone.now()
    publication(account, "Public release", published_at=now, platform_extra={field: public})
    for i in range(11):
        publication(
            account, f"Restricted record {i}", published_at=now, platform_extra={field: restricted[i % len(restricted)]}
        )
    html = client.get(detail(account)).content.decode()
    assert "Restricted record" not in html
    assert "Public release" in html and "?page=2#published-posts" not in html


@pytest.mark.parametrize(
    "platform,visible,hidden",
    [
        ("google_business", {"state": "LIVE"}, [{"state": s} for s in ("REJECTED", "PROCESSING", "SCHEDULED")]),
        ("devto", {"published": True}, [{"published": False}]),
        (
            "youtube",
            {"privacy_status": "public", "status": {"privacyStatus": "public", "uploadStatus": "processed"}},
            [
                {"privacy_status": "public", "status": {"privacyStatus": "private"}},
                {"status": {"uploadStatus": "rejected"}},
                {"status": {"uploadStatus": "deleted"}},
            ],
        ),
        # A successful TikTok upload without an explicit audience can be silently
        # downgraded to SELF_ONLY. A publish handle is not evidence of a public video.
        ("tiktok", {"privacy_level": "PUBLIC_TO_EVERYONE"}, [{}]),
    ],
)
def test_history_excludes_recorded_provider_refusals_and_ambiguous_tiktok_uploads(
    client, workspace, platform, visible, hidden
):
    account = account_in(workspace, "Moderated history", platform=platform)
    publication(account, "Recorded live", published_at=timezone.now(), platform_extra=visible)
    for i, extra in enumerate(hidden):
        publication(
            account,
            f"Withheld item {i}",
            published_at=timezone.now(),
            platform_extra=extra,
            platform_post_id="v_pub_file~finished" if platform == "tiktok" else "",
        )
    html = client.get(detail(account)).content.decode()
    assert "Recorded live" in html and "Withheld item" not in html


def test_profile_uses_last_account_follower_observation_not_flows_or_post_likes(client, workspace):
    account = account_in(workspace, "Selected profile", follower_count=999)
    other = account_in(workspace, "Sibling profile")
    then = timezone.now().replace(second=0, microsecond=0) - timedelta(days=5)
    snapshot(account, "followers", 431, captured_at=then)
    snapshot(account, "followers", 879, captured_at=then - timedelta(days=2))
    snapshot(other, "followers", 653117)
    snapshot(account, "follows", 654117)
    snapshot(account, "likes", 655117)
    pp = publication(account, "Post with likes", published_at=timezone.now())
    PostInsightsSnapshot.objects.create(platform_post=pp, date=then.date(), metric_key="likes", value=656117)

    html = client.get(detail(account)).content.decode()
    followers = metric(html, "followers")
    assert ">431<" in followers and then.isoformat() in followers and "Account analytics snapshot" in followers
    assert "Following" in metric(html, "following") and "Not available" in metric(html, "following")
    likes = metric(html, "likes_received_total")
    assert "Total likes received" in likes and "Not available" in likes
    assert all(str(n) not in html for n in (653117, 654117, 655117, 656117))


@pytest.mark.parametrize(
    "gate,notice",
    [
        ("role", "Your workspace role cannot view analytics."),
        ("disabled", "Analytics is not currently enabled for this platform."),
        ("disconnected", "Profile totals are unavailable for the current connection status."),
        ("reconnect", "Analytics access needs to be reconnected for this account."),
        ("attention", "Meta declined analytics access despite the granted permission."),
    ],
)
def test_blocked_metrics_leave_local_publications_visible_without_reading_snapshots(
    client, workspace, user, gate, notice
):
    account = account_in(workspace, "Permission check", platform="instagram", follower_count=879541)
    snapshot(account, "followers", 981254)
    publication(account, "Local entry still visible", published_at=timezone.now())
    if gate == "role":
        role = CustomRole.objects.create(
            organization=workspace.organization, name="Manage only", permissions={"manage_social_accounts": True}
        )
        WorkspaceMembership.objects.filter(user=user, workspace=workspace).update(custom_role=role)
    elif gate == "disabled":
        AnalyticsPlatformConfig.objects.update_or_create(platform="instagram", defaults={"is_enabled": False})
    elif gate == "disconnected":
        SocialAccount.objects.filter(pk=account.pk).update(connection_status="disconnected")
    elif gate == "reconnect":
        SocialAccount.objects.filter(pk=account.pk).update(analytics_needs_reconnect=True)
    else:
        SocialAccount.objects.filter(pk=account.pk).update(
            analytics_status="attention_required", analytics_error_reason="app_or_asset_access"
        )

    with CaptureQueriesContext(connection) as queries:
        response = client.get(detail(account))
    assert response.status_code == 200
    html = response.content.decode()
    assert notice in html and "Local entry still visible" in html
    assert "981254" not in html and "879541" not in html
    assert not any('"analytics_account_insights_snapshot"' in query["sql"] for query in queries)


@pytest.mark.parametrize(
    "platform,denied,unrelated",
    [
        ("facebook", "read_insights", "pages_messaging"),
        ("instagram", "instagram_manage_insights", "instagram_manage_messages"),
        ("instagram_login", "instagram_business_manage_insights", "instagram_business_manage_messages"),
    ],
)
def test_explicit_scope_readback_blocks_only_the_matching_analytics_access(
    client, workspace, platform, denied, unrelated
):
    account = account_in(workspace, "Marked grant", platform=platform, follower_count=561764, missing_scopes=[denied])
    with CaptureQueriesContext(connection) as queries:
        html = client.get(detail(account)).content.decode()
    assert "Analytics access needs to be reconnected for this account." in html and "561764" not in html
    assert not any('"analytics_account_insights_snapshot"' in q["sql"] for q in queries)
    SocialAccount.objects.filter(pk=account.pk).update(missing_scopes=[unrelated])
    assert ">561764<" in metric(client.get(detail(account)).content.decode(), "followers")


@pytest.mark.parametrize(
    "platform,label",
    [("youtube", "Subscribers"), ("pinterest", "Followers"), ("bluesky", "Followers"), ("mastodon", "Followers")],
)
def test_known_legacy_profile_total_preserves_source_and_unknown_capture_time(client, workspace, platform, label):
    account = account_in(
        workspace, "Historical profile", platform=platform, follower_count=84, last_health_check_at=timezone.now()
    )
    section = metric(client.get(detail(account)).content.decode(), "followers")
    assert label in section and ">84<" in section and "Saved account record" in section
    assert "Capture time not recorded" in section and "<time" not in section
    # An omitted provider field and a genuine zero were both written as 0 in the old account record.
    SocialAccount.objects.filter(pk=account.pk).update(follower_count=0)
    section = metric(client.get(detail(account)).content.decode(), "followers")
    assert "Not available" in section and ">0<" not in section


def test_youtube_uses_channel_profile_capture_time_and_links_its_source(client, workspace):
    observed = timezone.now().replace(second=0, microsecond=0) - timedelta(days=2)
    account = account_in(
        workspace,
        "UC1234567890123456789012",
        platform="youtube",
        follower_count=84,
        youtube_profile_refreshed_at=observed,
        last_health_check_at=timezone.now(),
    )
    html = client.get(detail(account)).content.decode()
    section = metric(html, "followers")
    assert ">84<" in section and observed.isoformat() in section
    assert "Capture time not recorded" not in section
    assert f'href="https://www.youtube.com/channel/{account.account_platform_id}"' in html


def test_cached_detail_neither_loads_external_avatars_nor_updates_platform_state(client, workspace, monkeypatch):
    import httpx

    def forbid_transport(*args, **kwargs):
        pytest.fail("Account detail attempted a platform request")

    target = account_in(workspace, "Cached name", avatar_url="https://avatars.example.com/target.jpg")
    account_in(workspace, "Sibling name", avatar_url="https://avatars.example.com/sibling.jpg")
    publication(target, "Cached title", published_at=timezone.now())
    snapshot(target, "followers", 199)
    monkeypatch.setattr(httpx.Client, "send", forbid_transport)
    with CaptureQueriesContext(connection) as queries:
        response = client.get(detail(target))
    html = response.content.decode()
    assert response.status_code == 200 and "Cached title" in html
    assert 'src="https://avatars.example.com/' not in html
    assert not [
        q
        for q in queries
        if q["sql"].startswith(("INSERT", "UPDATE", "DELETE"))
        and any(name in q["sql"] for name in ('"social_accounts_', '"analytics_', '"composer_', '"publisher_'))
    ]


def test_chinese_profile_explains_local_history_unknown_totals_and_data_source(client, workspace):
    account = account_in(workspace, "Photo Shop", follower_count=0)
    client.cookies["ui_lang"] = "zh"
    html = client.get(detail(account)).content.decode()
    for phrase in (
        "账号概况",
        "本站记录的已发布帖子",
        "并非该账号在平台上的完整发帖历史",
        "此工作区暂无可显示的该账号已发布帖子。",
        "暂无已核实的账号总数。",
        "关注数",
        "累计获赞数",
    ):
        assert phrase in html, phrase
    assert "Profile totals" not in html and "Total likes received" not in html
    snapshot(account, "followers", 31)
    assert "账号分析快照" in metric(client.get(detail(account)).content.decode(), "followers")


def test_empty_history_does_not_claim_restricted_publications_do_not_exist(client, workspace):
    account = account_in(workspace, "Private history", platform="mastodon")
    before = client.get(detail(account)).content.decode().split('id="published-posts"', 1)[1].split("</section>", 1)[0]
    publication(
        account,
        "Private release",
        published_at=timezone.now() - timedelta(days=1),
        platform_extra={"visibility": "private"},
    )
    after = client.get(detail(account)).content.decode().split('id="published-posts"', 1)[1].split("</section>", 1)[0]
    assert before == after
    assert "No published posts to show for this account in this workspace." in after


def test_settings_card_and_history_link_to_the_selected_account_without_bypassing_composer_permissions(
    client, workspace, user
):
    account = account_in(workspace, "Linked account", follower_count=151324)
    entry = publication(account, "Recorded post", published_at=timezone.now())
    card_url = reverse("social_accounts:list", args=[workspace.pk])
    card = client.get(card_url).content.decode().split(f'id="account-{account.pk}"', 1)[1]
    assert f'href="{detail(account)}"' in card and "View account profile" in card
    local = f"{reverse('composer:compose_edit', args=[workspace.pk, entry.post_id])}?account={account.pk}"
    assert f'href="{local}"' in client.get(detail(account)).content.decode()
    assert client.get(local).status_code == 200

    role = CustomRole.objects.create(
        organization=workspace.organization,
        name="Author-manager",
        permissions={"manage_social_accounts": True, "create_posts": True},
    )
    WorkspaceMembership.objects.filter(workspace=workspace, user=user).update(custom_role=role)
    html = client.get(detail(account)).content.decode()
    assert "Recorded post" in html and f'href="{local}"' not in html
    assert client.get(local).status_code == 403
    assert "151.3K" not in client.get(card_url).content.decode()
    Post.objects.filter(pk=entry.post_id).update(author=user)
    assert f'href="{local}"' in client.get(detail(account)).content.decode()


@pytest.mark.parametrize(
    "platform,native_id,extra,expected",
    [
        (
            "facebook",
            "654321",
            {"permalink_url": "https://www.facebook.com/reel/654321/"},
            "https://www.facebook.com/reel/654321/",
        ),
        ("facebook", "654321", {}, "https://www.facebook.com/123456_654321"),
        ("facebook", "123456_654321", {}, "https://www.facebook.com/123456_654321"),
        ("facebook", "654321", {"video_id": "654321"}, "https://www.facebook.com/654321"),
        ("facebook", "987654_654321", {}, None),
        ("youtube", "abcdefghijk", {}, "https://www.youtube.com/watch?v=abcdefghijk"),
        ("pinterest", "56789", {}, "https://www.pinterest.com/pin/56789/"),
        ("tiktok", "7412345678901234567", {}, "https://www.tiktok.com/@example_creator/video/7412345678901234567"),
        ("linkedin_company", "urn:li:share:56789", {}, "https://www.linkedin.com/feed/update/urn:li:share:56789/"),
        ("devto", "56789", {"url": "https://dev.to/tester/saved-article"}, "https://dev.to/tester/saved-article"),
        (
            "instagram_login",
            "178000000",
            {"permalink": "https://www.instagram.com/p/Ab_c3/"},
            "https://www.instagram.com/p/Ab_c3/",
        ),
        (
            "mastodon",
            "61456",
            {"url": "https://social.example.com/@tester/61456"},
            "https://social.example.com/@tester/61456",
        ),
        ("mastodon", "61456", {"url": "https://elsewhere.example.com/@tester/61456"}, None),
        (
            "threads",
            "654321",
            {"permalink": "https://www.threads.com/@example_creator/post/Ab_C3/"},
            "https://www.threads.com/@example_creator/post/Ab_C3/",
        ),
        ("threads", "654321", {}, None),
        (
            "bluesky",
            "at://did:plc:abcdefghijklmnopqrstuvwx/app.bsky.feed.post/3mf2y35apvc2i",
            {},
            "https://bsky.app/profile/did:plc:abcdefghijklmnopqrstuvwx/post/3mf2y35apvc2i",
        ),
        ("bluesky", "at://did:plc:bbcdefghijklmnopqrstuvwx/app.bsky.feed.post/3mf2y35apvc2i", {}, None),
        ("bluesky", "at://did:plc:abcdefghijklmnopqrstuvwx/app.bsky.feed.post/zmf2y35apvc2i", {}, None),
        (
            "google_business",
            "accounts/77/locations/88/localPosts/99",
            {"searchUrl": "https://local.google.com/place?id=10&use=posts&lpsid=99"},
            "https://local.google.com/place?id=10&use=posts&lpsid=99",
        ),
        (
            "google_business",
            "accounts/77/locations/88/localPosts/99",
            {"searchUrl": "https://local.google.com/place?id=10&use=posts&lpsid=90"},
            None,
        ),
        (
            "google_business",
            "accounts/77/locations/89/localPosts/99",
            {"searchUrl": "https://local.google.com/place?id=10&use=posts&lpsid=99"},
            None,
        ),
        ("instagram_login", "178000000", {}, None),  # An API media ID is not a public shortcode.
        (
            "tiktok",
            "v_pub_file~upload",
            {"privacy_level": "PUBLIC_TO_EVERYONE"},
            None,
        ),  # A handle is not a public video ID.
        ("facebook", "", {"permalink_url": "https://facebook.com.example.com/reel/123/"}, None),
        ("facebook", "", {"permalink_url": "https://www.facebook.com/l.php?u=https://example.com/"}, None),
        ("youtube", "bad&extra=x", {"link_url": "https://example.com/article"}, None),
    ],
)
def test_history_offers_only_trustworthy_platform_post_links(client, workspace, platform, native_id, extra, expected):
    account_platform_id = {"bluesky": "did:plc:abcdefghijklmnopqrstuvwx", "google_business": "locations/88"}.get(
        platform, "123456"
    )
    account = account_in(
        workspace,
        account_platform_id,
        platform=platform,
        account_handle="example_creator",
        instance_url="https://social.example.com",
    )
    publication(
        account,
        "Link example",
        published_at=timezone.now() - timedelta(minutes=1),
        platform_post_id=native_id,
        platform_extra=extra,
    )
    history = client.get(detail(account)).content.decode().split('id="published-posts"', 1)[1].split("</section>", 1)[0]
    assert "Link example" in history
    assert ("Open on platform" in history) is bool(expected)
    if expected:
        assert f'href="{escape(expected)}"' in history and 'rel="noopener noreferrer"' in history
    else:
        assert 'href="https://' not in history


def test_tiktok_totals_keep_verified_zero_independent_dates_and_provenance(client, workspace, settings):
    settings.PLATFORM_CREDENTIALS_FROM_ENV = {
        "tiktok": {"client_key": "test", "client_secret": "test", "account_stats_enabled": True}
    }
    account = account_in(
        workspace, "TikTok profile", platform="tiktok", follower_count=999, oauth_access_token="synthetic-profile"
    )
    record_token_scopes(
        "test", OAuthTokens(access_token="synthetic-profile", expires_in=3600, scope="user.info.stats"), enabled=True
    )
    other = account_in(workspace, "Other TikTok profile", platform="tiktok")
    when = timezone.now().replace(second=0, microsecond=0) - timedelta(days=3)
    earlier = when - timedelta(days=2)
    marked = {"source": "tiktok_user_info_v2", "classification": "account_total"}
    snapshot(account, "followers", 0, raw=marked, captured_at=when)
    snapshot(account, "followers", 71, raw=marked, captured_at=earlier)
    snapshot(account, "following", 17, raw=marked, captured_at=earlier)
    snapshot(account, "likes_received_total", 420, raw=marked, captured_at=when)
    snapshot(other, "public_video_count", 8543, raw=marked)
    snapshot(account, "public_video_count", 8544, raw={"source": "different", "classification": "account_total"})
    snapshot(account, "following", 8545, raw={"source": "tiktok_user_info_v2", "classification": "period"})
    snapshot(account, "likes", 8546, raw=marked)
    pp = publication(account, "Tracked video", published_at=when)
    PostInsightsSnapshot.objects.create(platform_post=pp, metric_key="likes", date=when.date(), value=8547)

    html = client.get(detail(account)).content.decode()
    for key, value, stamp in (("followers", 0, when), ("following", 17, earlier), ("likes_received_total", 420, when)):
        section = metric(html, key)
        assert f">{value}<" in section and stamp.isoformat() in section and "TikTok User Info snapshot" in section
    assert "Not available" in metric(html, "public_video_count")
    assert all(str(n) not in html for n in range(8543, 8548))


def test_last_valid_tiktok_capture_survives_incomplete_or_corrupt_newer_rows(client, workspace, settings):
    settings.PLATFORM_CREDENTIALS_FROM_ENV = {
        "tiktok": {"client_key": "test", "client_secret": "test", "account_stats_enabled": True}
    }
    account = account_in(workspace, "Last capture", platform="tiktok", oauth_access_token="synthetic-capture")
    record_token_scopes(
        "test", OAuthTokens(access_token="synthetic-capture", expires_in=3600, scope="user.info.stats"), enabled=True
    )
    marked = {"source": "tiktok_user_info_v2", "classification": "account_total"}
    now = timezone.now().replace(second=0, microsecond=0)
    previous = now - timedelta(days=7)
    valid = now - timedelta(days=5)
    snapshot(account, "public_video_count", 91, captured_at=previous, raw=marked)
    snapshot(account, "public_video_count", 0, captured_at=valid, raw=marked)
    # Reporting dates may be imported or repaired. Freshness is the actual observation time.
    AccountInsightsSnapshot.objects.filter(social_account=account, value=91).update(date=now.date())
    snapshot(account, "public_video_count", 12.5, captured_at=now - timedelta(days=3), raw=marked)
    snapshot(
        account, "public_video_count", 403, captured_at=now - timedelta(days=2), raw=marked, errors={"status": "failed"}
    )
    # The FloatField silently rounds this integer; even a marked old observation cannot prove its exact count.
    snapshot(account, "public_video_count", (1 << 53) + 1, captured_at=now - timedelta(days=1), raw=marked)
    snapshot(account, "public_video_count", 99, captured_at=now + timedelta(days=1), raw=marked)
    with CaptureQueriesContext(connection) as queries:
        section = metric(client.get(detail(account)).content.decode(), "public_video_count")
    assert ">0<" in section and valid.isoformat() in section and "TikTok User Info snapshot" in section
    assert sum('"analytics_account_insights_snapshot"' in q["sql"] for q in queries) == 1


@pytest.mark.parametrize(
    "enabled,notice",
    [
        (False, "TikTok account statistics are not enabled for this connection."),
        (True, "This connection has no confirmed current permission for TikTok account statistics."),
    ],
)
def test_tiktok_visibility_requires_opt_in_and_evidence_for_this_connection(
    client, workspace, settings, enabled, notice
):
    settings.PLATFORM_CREDENTIALS_FROM_ENV = {
        "tiktok": {"client_key": "test", "client_secret": "test", "account_stats_enabled": enabled}
    }
    account = account_in(workspace, "No stats access", platform="tiktok", oauth_access_token="synthetic-selected")
    record_token_scopes(
        "test", OAuthTokens(access_token="synthetic-sibling", expires_in=3600, scope="user.info.stats"), enabled=True
    )
    record_token_scopes(
        "other-app",
        OAuthTokens(access_token="synthetic-selected", expires_in=3600, scope="user.info.stats"),
        enabled=True,
    )
    snapshot(account, "followers", 148507, raw={"source": "tiktok_user_info_v2", "classification": "account_total"})
    with CaptureQueriesContext(connection) as queries:
        html = client.get(detail(account)).content.decode()
    assert notice in html and "148507" not in html
    assert not any('"analytics_account_insights_snapshot"' in query["sql"] for query in queries)


@pytest.mark.parametrize("platform", ["instagram", "tiktok"])
def test_known_expired_analytics_credential_is_not_refreshed_by_profile(client, workspace, settings, platform):
    expired = timezone.now() - timedelta(hours=1)
    if platform == "instagram":
        fields = {
            "analytics_status": "ready",
            "facebook_user_token_expires_at": expired,
            "oauth_facebook_user_access_token": "synthetic-user",
        }
        notice = "Your Facebook access for Instagram analytics has expired or is no longer valid."
    else:
        settings.PLATFORM_CREDENTIALS_FROM_ENV = {
            "tiktok": {"client_key": "test", "client_secret": "test", "account_stats_enabled": True}
        }
        fields = {"token_expires_at": expired, "oauth_access_token": "synthetic-expired"}
        record_token_scopes(
            "test",
            OAuthTokens(access_token="synthetic-expired", expires_in=3600, scope="user.info.stats"),
            enabled=True,
        )
        notice = "This connection has no confirmed current permission for TikTok account statistics."
    account = account_in(workspace, "Expired credential", platform=platform, follower_count=74153, **fields)
    snapshot(
        account,
        "followers",
        74153,
        raw={"source": "tiktok_user_info_v2", "classification": "account_total"} if platform == "tiktok" else {},
    )
    with CaptureQueriesContext(connection) as queries:
        html = client.get(detail(account)).content.decode()
    assert notice in html and "74153" not in html
    assert not any('"analytics_account_insights_snapshot"' in q["sql"] for q in queries)
    account.refresh_from_db()
    assert account.connection_status == "connected" and not account.analytics_needs_reconnect


def test_flag_and_previous_grant_are_not_an_enabled_tiktok_integration_without_configured_app(
    client, workspace, settings
):
    settings.PLATFORM_CREDENTIALS_FROM_ENV = {"tiktok": {"client_key": "test", "account_stats_enabled": True}}
    account = account_in(workspace, "Removed app", platform="tiktok", oauth_access_token="synthetic-old-app")
    record_token_scopes(
        "test", OAuthTokens(access_token="synthetic-old-app", expires_in=3600, scope="user.info.stats"), enabled=True
    )
    snapshot(account, "following", 5712, raw={"source": "tiktok_user_info_v2", "classification": "account_total"})
    html = client.get(detail(account)).content.decode()
    assert (
        "TikTok account statistics are not enabled for this connection." in html and "data-profile-metric=" not in html
    )
