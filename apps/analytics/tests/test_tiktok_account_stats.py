"""TikTok account totals: real OAuth/sync code, in-process HTTP responses only."""

from datetime import timedelta
from unittest.mock import Mock

import httpx
import pytest
from django.utils import timezone

from apps.analytics.models import AccountInsightsSnapshot, PostInsightsSnapshot, TikTokStatsGrant
from apps.analytics.tasks import backfill_account_analytics, sync_all_account_analytics
from apps.composer.models import PlatformPost, Post
from apps.social_accounts.models import AnalyticsPlatformConfig, SocialAccount
from apps.social_accounts.provider_factory import _get_provider_for_platform
from apps.social_accounts.views import _create_or_update_account
from apps.workspaces.models import Workspace

pytestmark = pytest.mark.django_db


@pytest.fixture
def workspace(organization, settings):
    settings.PLATFORM_CREDENTIALS_FROM_ENV = {
        "tiktok": {"client_key": "qa-client", "client_secret": "qa-secret", "account_stats_enabled": True}
    }
    AnalyticsPlatformConfig.objects.update_or_create(platform="tiktok", defaults={"is_enabled": True})
    return Workspace.objects.create(name="TikTok QA", organization=organization)


@pytest.fixture
def wire(monkeypatch):
    replies = Mock()

    def send(client, request, **kwargs):
        status, body = replies(request)
        return httpx.Response(status, json=body, request=request)

    monkeypatch.setattr(httpx.Client, "send", send)
    return replies


def connect(workspace, wire, scope="user.info.basic,video.list,user.info.stats", token="qa-access"):
    provider = _get_provider_for_platform("tiktok", workspace.organization_id)
    token_body = {"access_token": token, "expires_in": 7200, "refresh_token": "qa-refresh"}
    if scope is not None:
        token_body["scope"] = scope
    wire.side_effect = [
        (200, token_body),
        (200, {"data": {"user": {"open_id": "qa-user", "display_name": "Tester"}}, "error": {"code": "ok"}}),
    ]
    tokens = provider.exchange_code("qa-code", "https://example.com/callback")
    profile = provider.get_profile(tokens.access_token)
    account = _create_or_update_account(
        workspace_id=workspace.pk,
        platform="tiktok",
        profile=profile,
        access_token=tokens.access_token,
        refresh_token=tokens.refresh_token,
        expires_in=tokens.expires_in,
    )
    assert [call.args[0].url.path for call in wire.call_args_list] == ["/v2/oauth/token/", "/v2/user/info/"]
    assert wire.call_args.args[0].url.params["fields"] == "open_id,union_id,avatar_url,display_name"
    wire.reset_mock()
    return account


def stats(**fields):
    return 200, {"data": {"user": fields}, "error": {"code": "ok"}}


def test_backfill_records_authorized_totals_only_on_capture_day(workspace, wire):
    account = connect(workspace, wire)
    wire.side_effect = [stats(follower_count=103, following_count=0, likes_count=5029, video_count=17)]
    started = timezone.now()
    backfill_account_analytics.now(str(account.pk), days=60)
    ended = timezone.now()

    rows = AccountInsightsSnapshot.objects.filter(social_account=account)
    assert dict(rows.values_list("metric_key", "value")) == {
        "followers": 103,
        "following": 0,
        "likes_received_total": 5029,
        "public_video_count": 17,
    }
    assert all(row.date == row.captured_at.date() and started <= row.captured_at <= ended for row in rows)
    assert all(row.raw == {"source": "tiktok_user_info_v2", "classification": "account_total"} for row in rows)
    assert wire.call_count == 1
    request = wire.call_args.args[0]
    assert (request.method, request.url.path) == ("GET", "/v2/user/info/")
    assert request.headers["Authorization"] == "Bearer qa-access"
    assert request.url.params["fields"] == "follower_count,following_count,likes_count,video_count"


def tracked_video(account):
    post = Post.objects.create(workspace=account.workspace, caption="Test video")
    return PlatformPost.objects.create(
        post=post, social_account=account, status="published", platform_post_id="123", published_at=timezone.now()
    )


def video(likes):
    return 200, {"data": {"videos": [{"id": "123", "like_count": likes, "view_count": 75}]}, "error": {"code": "ok"}}


@pytest.mark.parametrize(
    "scope", [None, "", "video.list", "user.info.stats.extra,video.list", "video.list,USER.INFO.STATS"]
)
def test_unproven_grant_reads_only_videos_never_invents_account_totals(workspace, wire, scope):
    account = connect(workspace, wire, scope=scope)
    # A legacy token can have a working video grant even if the exchange did
    # not return its scope list. Its video success is not evidence for stats.
    pp = tracked_video(account)
    wire.side_effect = [video(25)]
    sync_all_account_analytics.now()
    sync_all_account_analytics.now()
    assert [call.args[0].url.path for call in wire.call_args_list] == ["/v2/video/query/"]
    assert PostInsightsSnapshot.objects.get(platform_post=pp, metric_key="likes").value == 25
    assert not AccountInsightsSnapshot.objects.filter(social_account=account).exists()
    account.refresh_from_db()
    assert not account.analytics_needs_reconnect


@pytest.mark.parametrize(
    "status,body",
    [
        (401, {"error": {"code": "scope_not_authorized"}}),
        (400, {"code": "scope_permission_missed"}),
        (401, {"error": {"code": "access_token_invalid"}}),
        (200, {"error": {"code": "scope_not_authorized"}, "data": {"user": {"likes_count": 0}}}),
    ],
)
def test_refusal_stops_stats_calls_but_keeps_video_sync_and_last_observation(workspace, wire, status, body):
    account = connect(workspace, wire)
    wire.side_effect = [stats(likes_count=300)]
    backfill_account_analytics.now(str(account.pk))
    row = AccountInsightsSnapshot.objects.get(social_account=account, metric_key="likes_received_total")
    last_observed = row.captured_at
    pp = tracked_video(account)
    wire.reset_mock()
    wire.side_effect = [(status, body), video(10), video(11)]
    backfill_account_analytics.now(str(account.pk))
    backfill_account_analytics.now(str(account.pk))
    assert [c.args[0].url.path for c in wire.call_args_list] == [
        "/v2/user/info/",
        "/v2/video/query/",
        "/v2/video/query/",
    ]
    row.refresh_from_db()
    assert (row.value, row.captured_at) == (300, last_observed)
    assert PostInsightsSnapshot.objects.get(platform_post=pp, metric_key="likes").value == 11
    account.refresh_from_db()
    assert not account.analytics_needs_reconnect
    assert account.connection_status == "connected"


def test_transient_failure_preserves_observation_and_can_recover_with_a_true_zero(workspace, wire):
    account = connect(workspace, wire)
    wire.side_effect = [
        stats(likes_count=60, follower_count=18),
        (503, {"error": {"code": "internal_error", "message": "Permission service temporarily unavailable"}}),
        stats(likes_count=0, follower_count=None, following_count=False, video_count=-1),
    ]
    backfill_account_analytics.now(str(account.pk))
    rows = AccountInsightsSnapshot.objects.filter(social_account=account)
    before = dict(rows.values_list("metric_key", "captured_at"))
    backfill_account_analytics.now(str(account.pk))
    assert dict(rows.values_list("metric_key", "captured_at")) == before
    account.refresh_from_db()
    assert not account.analytics_needs_reconnect
    backfill_account_analytics.now(str(account.pk))
    assert dict(rows.values_list("metric_key", "value")) == {"followers": 18, "likes_received_total": 0}
    assert rows.get(metric_key="followers").captured_at == before["followers"]
    assert rows.get(metric_key="likes_received_total").captured_at > before["likes_received_total"]


@pytest.mark.parametrize("refreshed_scope", [None, "video.list"])
def test_narrower_refresh_invalidates_receipt_even_while_opt_in_is_off(workspace, wire, settings, refreshed_scope):
    # A deployment can turn collection off and then back on before the previous
    # access token expires. TikTok's newer scope report must still win.
    account = connect(workspace, wire)
    config = settings.PLATFORM_CREDENTIALS_FROM_ENV["tiktok"]
    config["account_stats_enabled"] = False
    wire.side_effect = []
    backfill_account_analytics.now(str(account.pk))
    wire.assert_not_called()
    body = {"access_token": account.oauth_access_token, "refresh_token": "qa-replacement", "expires_in": 7200}
    if refreshed_scope is not None:
        body["scope"] = refreshed_scope
    wire.side_effect = [(200, body)]
    provider = _get_provider_for_platform("tiktok", workspace.organization_id)
    account.refresh_oauth_token(provider, enqueue_backfill=False)
    assert wire.call_args.args[0].url.path == "/v2/oauth/token/"
    config["account_stats_enabled"] = True
    wire.reset_mock()
    wire.side_effect = []
    backfill_account_analytics.now(str(account.pk))
    wire.assert_not_called()
    assert not AccountInsightsSnapshot.objects.filter(social_account=account).exists()


def test_inflight_response_cannot_write_after_the_account_credential_changes(workspace, wire):
    account = connect(workspace, wire)

    def replace_token(request):
        assert request.url.path == "/v2/user/info/"
        SocialAccount.objects.filter(pk=account.pk).update(oauth_access_token="qa-different")
        return stats(follower_count=99)

    wire.side_effect = replace_token
    backfill_account_analytics.now(str(account.pk))
    assert wire.call_count == 1
    assert not AccountInsightsSnapshot.objects.filter(social_account=account).exists()


def test_inflight_response_cannot_write_after_same_token_loses_stats(workspace, wire):
    account = connect(workspace, wire)
    provider = _get_provider_for_platform("tiktok", workspace.organization_id)

    def concurrent_refresh(request):
        if request.url.path == "/v2/oauth/token/":
            return 200, {
                "access_token": "qa-access",
                "refresh_token": "qa-rotated",
                "expires_in": 7200,
                "scope": "video.list",
            }
        assert request.url.path == "/v2/user/info/"
        account.refresh_oauth_token(provider, enqueue_backfill=False)
        return stats(likes_count=99)

    wire.side_effect = concurrent_refresh
    backfill_account_analytics.now(str(account.pk))
    assert wire.call_count == 2
    assert not AccountInsightsSnapshot.objects.filter(social_account=account).exists()


@pytest.mark.parametrize("mismatch", ["token", "client", "expiry"])
def test_positive_grant_is_not_transferable_to_another_token_app_or_expiry(workspace, wire, settings, mismatch):
    account = connect(workspace, wire)
    if mismatch == "token":
        SocialAccount.objects.filter(pk=account.pk).update(oauth_access_token="qa-unproven")
    elif mismatch == "client":
        settings.PLATFORM_CREDENTIALS_FROM_ENV["tiktok"]["client_key"] = "qa-other-app"
    else:
        TikTokStatsGrant.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
    wire.side_effect = []
    backfill_account_analytics.now(str(account.pk))
    wire.assert_not_called()
    assert not AccountInsightsSnapshot.objects.filter(social_account=account).exists()


def test_regular_rotation_can_confirm_stats_for_a_preexisting_account(workspace, wire):
    account = connect(workspace, wire, scope="video.list")
    SocialAccount.objects.filter(pk=account.pk).update(token_expires_at=timezone.now())
    wire.side_effect = [
        (
            200,
            {
                "access_token": "qa-new",
                "refresh_token": "qa-next",
                "expires_in": 7200,
                "scope": "video.list,user.info.stats",
            },
        ),
        stats(follower_count=0, likes_count="0", video_count=4.0),
    ]
    sync_all_account_analytics.now()
    assert [c.args[0].url.path for c in wire.call_args_list] == ["/v2/oauth/token/", "/v2/user/info/"]
    assert wire.call_args.args[0].headers["Authorization"] == "Bearer qa-new"
    assert dict(AccountInsightsSnapshot.objects.filter(social_account=account).values_list("metric_key", "value")) == {
        "followers": 0,
    }


def test_explicit_revoke_invalidates_local_grant_before_next_sync(workspace, wire):
    account = connect(workspace, wire)
    provider = _get_provider_for_platform("tiktok", workspace.organization_id)
    wire.side_effect = [(200, {})]
    assert provider.revoke_token(account.oauth_access_token)
    assert wire.call_args.args[0].url.path == "/v2/oauth/revoke/"
    wire.reset_mock()
    wire.side_effect = []
    backfill_account_analytics.now(str(account.pk))
    wire.assert_not_called()


def test_legacy_or_unrelated_daily_row_does_not_block_first_native_capture(workspace, wire):
    account = connect(workspace, wire)
    AccountInsightsSnapshot.objects.create(
        social_account=account, date=timezone.now().date(), metric_key="views", value=70
    )
    wire.side_effect = [stats(video_count=8)]
    sync_all_account_analytics.now()
    sync_all_account_analytics.now()
    assert wire.call_count == 1
    assert AccountInsightsSnapshot.objects.get(social_account=account, metric_key="public_video_count").value == 8


def test_a_bad_or_unrepresentable_counter_cannot_round_or_lose_other_values(workspace, wire):
    account = connect(workspace, wire)
    wire.side_effect = [stats(follower_count=3, following_count=10**35, likes_count=2**53 + 1, video_count=0)]
    backfill_account_analytics.now(str(account.pk))
    rows = AccountInsightsSnapshot.objects.filter(social_account=account)
    assert dict(rows.values_list("metric_key", "value")) == {"followers": 3, "public_video_count": 0}


@pytest.mark.parametrize("reason", ["disconnected", "reconnect", "expired"])
def test_backfill_does_not_read_optional_stats_with_an_inactive_connection(workspace, wire, reason):
    account = connect(workspace, wire)
    fields = {
        "disconnected": {"connection_status": "disconnected"},
        "reconnect": {"analytics_needs_reconnect": True},
        "expired": {"token_expires_at": timezone.now(), "oauth_refresh_token": ""},
    }[reason]
    SocialAccount.objects.filter(pk=account.pk).update(**fields)
    wire.side_effect = [stats(follower_count=42)]
    backfill_account_analytics.now(str(account.pk))
    wire.assert_not_called()
    assert not AccountInsightsSnapshot.objects.filter(social_account=account).exists()


@pytest.mark.parametrize("change", ["app", "opt_out", "analytics_disabled"])
def test_inflight_account_totals_respect_changed_app_or_platform_config(workspace, settings, wire, change):
    from apps.credentials.models import PlatformCredential

    credentials = settings.PLATFORM_CREDENTIALS_FROM_ENV.pop("tiktok")
    app = PlatformCredential.objects.create(
        organization=workspace.organization, platform="tiktok", credentials=credentials
    )
    account = connect(workspace, wire)

    def change_during_request(request):
        assert request.url.path == "/v2/user/info/"
        if change == "analytics_disabled":
            AnalyticsPlatformConfig.objects.filter(platform="tiktok").update(is_enabled=False)
        else:
            update = {"account_stats_enabled": False} if change == "opt_out" else {"client_key": "qa-other"}
            app.credentials = {**credentials, **update}
            app.save(update_fields=["credentials"])
        return stats(likes_count=7)

    wire.side_effect = change_during_request
    backfill_account_analytics.now(str(account.pk))
    assert wire.call_count == 1
    assert not AccountInsightsSnapshot.objects.filter(social_account=account).exists()
