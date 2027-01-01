"""Read-only projections for an already-authorized social account's detail page."""

import re
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import parse_qs, urlsplit

from django.core.paginator import Paginator
from django.db.models import F, Q, Window
from django.db.models.functions import Floor, RowNumber
from django.utils import timezone

from apps.analytics.instagram_access import INSIGHTS_SCOPE
from apps.analytics.instagram_access import MESSAGES as INSTAGRAM_ACCESS_MESSAGES
from apps.analytics.models import AccountInsightsSnapshot
from apps.analytics.services import CAUSE_NO_API, analytics_availability
from apps.analytics.tiktok_access import SOURCE as TIKTOK_TOTALS_SOURCE
from apps.analytics.tiktok_access import has_stats_grant
from apps.composer.models import PlatformPost
from apps.credentials.models import derive_is_configured, resolve_platform_credentials
from apps.members.decorators import can_edit_post
from apps.social_accounts.models import AnalyticsPlatformConfig, SocialAccount

# get_profile (or the account picker) records a real positive follower total on
# these integrations. Zero is ambiguous: SocialAccount.follower_count defaults to it.
PROFILE_FOLLOWER_PLATFORMS = {"facebook", "instagram", "instagram_login", "pinterest", "youtube", "bluesky", "mastodon"}
META_INSIGHTS_SCOPE = {
    "facebook": "read_insights",
    "instagram": INSIGHTS_SCOPE,
    "instagram_login": "instagram_business_manage_insights",
}


@dataclass
class ProfileMetric:
    key: str
    label: str
    value: int | None = None
    source: str = ""
    captured_at: datetime | None = None


def base_analytics_denial_reason(
    *,
    platform: str,
    connection_status: str,
    analytics_status: str,
    facebook_user_token_expires_at: datetime | None,
    analytics_needs_reconnect: bool,
    missing_scopes,
    enabled_platforms: list[str],
    now: datetime,
    instagram_analytics_message: str = "",
) -> str:
    """Shared non-TikTok analytics eligibility check used by profile detail and member home."""
    if connection_status != SocialAccount.ConnectionStatus.CONNECTED:
        return "Profile totals are unavailable for the current connection status."
    verdict = analytics_availability(platform, enabled_platforms)
    if verdict and verdict.cause != CAUSE_NO_API:
        return verdict.message
    if platform not in enabled_platforms:
        return "Analytics is not currently enabled for this platform."
    if platform == "instagram" and analytics_status not in (
        SocialAccount.AnalyticsStatus.UNKNOWN,
        SocialAccount.AnalyticsStatus.READY,
    ):
        return instagram_analytics_message or "Analytics access for this account could not be confirmed."
    if platform == "instagram" and facebook_user_token_expires_at and facebook_user_token_expires_at <= now:
        return INSTAGRAM_ACCESS_MESSAGES["expired_user_token"]
    # A scope readback can report the missing grant before the next sync runs.
    # Missing publishing or messaging permissions do not deny profile statistics.
    scope = META_INSIGHTS_SCOPE.get(platform)
    if analytics_needs_reconnect or (scope and scope in (missing_scopes or [])):
        return "Analytics access needs to be reconnected for this account."
    return ""


def metrics_notice(account, permissions):
    if not permissions.get("view_analytics"):
        return "Your workspace role cannot view analytics."
    now = timezone.now()
    denial = base_analytics_denial_reason(
        platform=account.platform,
        connection_status=account.connection_status,
        analytics_status=account.analytics_status,
        facebook_user_token_expires_at=account.facebook_user_token_expires_at,
        analytics_needs_reconnect=account.analytics_needs_reconnect,
        missing_scopes=account.missing_scopes,
        enabled_platforms=AnalyticsPlatformConfig.enabled_platforms(),
        now=now,
        instagram_analytics_message=account.instagram_analytics_message,
    )
    if denial:
        return denial
    if account.platform == "tiktok":
        credentials = resolve_platform_credentials("tiktok", account.workspace.organization_id)
        if credentials.get("account_stats_enabled") is not True or not derive_is_configured("tiktok", credentials):
            return "TikTok account statistics are not enabled for this connection."
        expired = account.token_expires_at and account.token_expires_at <= now
        if (
            expired
            or not account.oauth_access_token
            or not has_stats_grant(credentials["client_key"], account.oauth_access_token)
        ):
            return "This connection has no confirmed current permission for TikTok account statistics."
    return ""


def verified_follower_count(account, permissions) -> int | None:
    """Verified follower/subscriber total matching account detail, or ``None`` when unknown."""
    if metrics_notice(account, permissions):
        return None
    return profile_metrics(account)[0].value


def profile_metrics(account):
    followers = ProfileMetric("followers", "Subscribers" if account.platform == "youtube" else "Followers")
    metrics = [
        followers,
        ProfileMetric("following", "Following"),
        ProfileMetric("likes_received_total", "Total likes received"),
    ]
    # Counts live in a FloatField; above its safe integer range a saved value can be a rounded neighbour.
    # This queryset stays lazy for platforms with account-record-only totals.
    observed = AccountInsightsSnapshot.objects.filter(
        social_account=account, errors={}, captured_at__lte=timezone.now(), value=Floor("value"), value__lt=1 << 53
    )
    if account.platform == "tiktok":
        metrics.append(ProfileMetric("public_video_count", "Public videos"))
        by_key = {metric.key: metric for metric in metrics}
        recorded = (
            observed.filter(
                metric_key__in=by_key,
                raw=TIKTOK_TOTALS_SOURCE,
                value__gte=0,
            )
            .annotate(
                rank=Window(
                    RowNumber(), partition_by=F("metric_key"), order_by=[F("captured_at").desc(), F("pk").desc()]
                )
            )
            .filter(rank=1)
        )
        for key, value, stamp in recorded.values_list("metric_key", "value", "captured_at"):
            metric = by_key[key]
            metric.value, metric.source, metric.captured_at = int(value), "TikTok User Info snapshot", stamp
        return metrics
    if account.platform in {"instagram", "instagram_login"}:
        # Legacy Instagram providers wrote zero even when a successful profile
        # response omitted followers_count. Those zeros have no field-level evidence.
        row = observed.filter(metric_key="followers", value__gt=0).order_by("-captured_at", "-pk").first()
        if row:
            followers.value, followers.source, followers.captured_at = (
                int(row.value),
                "Account analytics snapshot",
                row.captured_at,
            )
    # A profile record (e.g. Mastodon) is independent of aggregate post analytics.
    # updated_at and last_health_check_at can advance even when no data was fetched.
    if followers.value is None and account.platform in PROFILE_FOLLOWER_PLATFORMS and account.follower_count > 0:
        followers.value, followers.source = account.follower_count, "Saved account record"
        # YouTube's channel verification writes the profile fields and this
        # dedicated stamp together. An ordinary connection health check does not.
        if account.platform == "youtube":
            followers.captured_at = account.youtube_profile_refreshed_at
    return metrics


def native_post_url(account, post):
    """Use a stored post permalink or a known public ID format; never resolve an ID over the network."""
    platform, native_id = account.platform, post.platform_post_id
    extra = post.platform_extra if isinstance(post.platform_extra, dict) else {}
    if platform == "facebook":
        saved = extra.get("permalink_url")
        if isinstance(saved, str) and re.fullmatch(
            r"https://(?:www\.)?facebook\.com/(?:reel|[\w.-]+/(?:videos|posts))/[\w-]+/?", saved, re.ASCII
        ):
            return saved
        if re.fullmatch(r"[0-9]+", account.account_platform_id):
            if re.fullmatch(rf"{account.account_platform_id}_[0-9]+", native_id):
                return f"https://www.facebook.com/{native_id}"
            if re.fullmatch(r"[0-9]+", native_id):
                if native_id == extra.get("video_id") and not extra.get("post_id"):
                    return f"https://www.facebook.com/{native_id}"
                return f"https://www.facebook.com/{account.account_platform_id}_{native_id}"
    elif platform in {"instagram", "instagram_login"}:
        saved = extra.get("permalink")
        if isinstance(saved, str) and re.fullmatch(
            r"https://(?:www\.)?instagram\.com/(?:p|reel|tv)/[\w-]+/?", saved, re.ASCII
        ):
            return saved
    elif platform == "youtube" and re.fullmatch(r"[\w-]{11}", native_id, re.ASCII):
        return f"https://www.youtube.com/watch?v={native_id}"
    elif platform == "pinterest" and re.fullmatch(r"[0-9]+", native_id):
        return f"https://www.pinterest.com/pin/{native_id}/"
    elif platform == "tiktok" and re.fullmatch(r"[0-9]{19}", native_id):
        handle = account.account_handle.removeprefix("@")
        if re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.]*", handle):
            return f"https://www.tiktok.com/@{handle}/video/{native_id}"
    elif platform in {"linkedin_company", "linkedin_personal"} and re.fullmatch(
        r"urn:li:(?:share|ugcPost):[0-9]+", native_id
    ):
        return f"https://www.linkedin.com/feed/update/{native_id}/"
    elif platform == "devto":
        saved = extra.get("url")
        if isinstance(saved, str) and re.fullmatch(r"https://dev\.to/[\w-]+/[\w-]+/?", saved, re.ASCII):
            return saved
    elif platform == "threads":
        saved = extra.get("permalink")
        if isinstance(saved, str) and re.fullmatch(
            r"https://(?:www\.)?threads\.(?:com|net)/@[\w.]+/post/[\w-]+/?", saved, re.ASCII
        ):
            return saved
    elif platform == "bluesky":
        record = re.fullmatch(r"at://(did:plc:[a-z2-7]{24})/app\.bsky\.feed\.post/([2-7a-j][a-z2-7]{12})", native_id)
        if record and record[1] == account.account_platform_id:
            return f"https://bsky.app/profile/{record[1]}/post/{record[2]}"
    elif platform == "google_business":
        saved = extra.get("searchUrl")
        resource = re.fullmatch(r"(accounts/[0-9]+)/(locations/[0-9]+)/localPosts/([0-9]+)", native_id)
        if (
            resource
            and account.account_platform_id in (resource[1], resource[2], f"{resource[1]}/{resource[2]}")
            and isinstance(saved, str)
            and re.fullmatch(r"https://local\.google\.com/place\?[a-z0-9=&]+", saved)
        ):
            query = parse_qs(urlsplit(saved).query, keep_blank_values=True)
            if (
                query.keys() == {"id", "use", "lpsid"}
                and len(query["id"]) == 1
                and re.fullmatch(r"[0-9]+", query["id"][0])
                and query["use"] == ["posts"]
                and query["lpsid"] == [resource[3]]
            ):
                return saved
    elif platform == "mastodon":
        saved, origin = extra.get("url"), account.instance_url.rstrip("/")
        if (
            isinstance(saved, str)
            and re.fullmatch(r"https://[a-z0-9.-]+(?::[0-9]+)?", origin, re.I)
            and re.fullmatch(r"[0-9]+", native_id)
            and re.fullmatch(rf"{re.escape(origin)}/@[\w.-]+/{native_id}/?", saved, re.ASCII)
        ):
            return saved
    return ""


def published_page(request, account):
    rows = (
        PlatformPost.objects.filter(
            Q(published_at__lte=timezone.now()) | Q(published_at__isnull=True),
            social_account=account,
            post__workspace_id=account.workspace_id,
            status=PlatformPost.Status.PUBLISHED,
        )
        .select_related("post")
        .order_by(F("published_at").desc(nulls_last=True), "-pk")
    )
    # Apply recorded audience/moderation restrictions before counting or slicing.
    # These are local publishing records; absence of a native state is not a
    # claim that the post is still visible on that platform today.
    if account.platform == "tiktok":
        # An implicit audience can be downgraded to SELF_ONLY. In that case
        # only a final, publicly available video ID is evidence to include it.
        rows = rows.filter(
            Q(platform_extra__privacy_level="PUBLIC_TO_EVERYONE")
            | Q(platform_extra__privacy_level__isnull=True, platform_post_id__regex=r"^[0-9]{19}$")
        )
    allowed_if_recorded = {
        "youtube": {
            "privacy_status": ("public",),
            "status__privacyStatus": ("public",),
            "status__uploadStatus": ("processed",),
        },
        "mastodon": {"visibility": ("public",)},
        "google_business": {"state": ("LIVE", "RECURRING")},
        "devto": {"published": (True,)},
    }
    for key, allowed in allowed_if_recorded.get(account.platform, {}).items():
        path = f"platform_extra__{key}"
        rows = rows.filter(Q(**{f"{path}__isnull": True}) | Q(**{f"{path}__in": allowed}))
    page = Paginator(rows, 10).get_page(request.GET.get("page"))
    page.object_list = [
        {
            "snippet": pp.effective_title or pp.effective_caption,
            "published_at": pp.published_at,
            "post_id": pp.post_id,
            "can_open": can_edit_post(request, pp.post),
            "native_url": native_post_url(account, pp),
        }
        for pp in page.object_list
    ]
    return page
