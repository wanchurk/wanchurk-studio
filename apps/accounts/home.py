"""Read-only, identity-scoped summaries for the member landing page."""

from __future__ import annotations

from collections import defaultdict
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from allauth.account.models import EmailAddress
from django.db import connections
from django.db.models import Count, Min, Q
from django.db.models.functions import Coalesce, Floor
from django.utils import timezone

from apps.analytics.metrics import PLATFORM_METRICS
from apps.analytics.models import AccountInsightsSnapshot, PostInsightsSnapshot, TikTokStatsGrant
from apps.analytics.tiktok_access import SOURCE as TIKTOK_TOTALS_SOURCE
from apps.analytics.tiktok_access import _key as tiktok_grant_key
from apps.calendar.delivery_history import history_filter, history_period
from apps.common.context_processors import _CONNECT_SUGGESTION_ORDER
from apps.common.extensions import get_context
from apps.common.templatetags.common_extras import canonical_platform, platform_brand_label
from apps.composer.models import PlatformPost
from apps.credentials.models import derive_is_configured, resolve_platform_credentials
from apps.social_accounts.models import AnalyticsPlatformConfig, PlatformVisibility, SocialAccount
from apps.social_accounts.profile import PROFILE_FOLLOWER_PLATFORMS, base_analytics_denial_reason

# Per-post unique ``reach`` is deduplicated per post and must not be summed across posts.
_VIEW_KEYS: tuple[str, ...] = ("views", "impressions")
_LIKE_KEYS: tuple[str, ...] = ("likes", "reactions", "saves")
_COMMENT_KEYS: tuple[str, ...] = ("comments", "replies")
_ALL_POST_METRIC_KEYS: tuple[str, ...] = _VIEW_KEYS + _LIKE_KEYS + _COMMENT_KEYS

_CANONICAL_ORDER: tuple[str, ...] = tuple(dict.fromkeys(canonical_platform(p) for p in _CONNECT_SUGGESTION_ORDER))
_ORDER_RANK: dict[str, int] = {cid: idx for idx, cid in enumerate(_CANONICAL_ORDER)}


def _fmt_compact(val: int | None) -> str | None:
    if val is None:
        return None
    if val >= 1_000_000:
        s = f"{val / 1_000_000:.2f}"
        return (s[:-3] if s.endswith(".00") else s) + "M"
    if val >= 10_000:
        s = f"{val / 1_000:.1f}"
        return (s[:-2] if s.endswith(".0") else s) + "K"
    return f"{val:,}"


def _fmt_int(val: int | None) -> str | None:
    return f"{val:,}" if val is not None else None


def _latest_distinct_values(queryset, distinct_fields: tuple[str, ...]):
    """Yield newest row per ``distinct_fields`` using Postgres DISTINCT ON with SQLite fallback."""
    if connections[queryset.db].features.can_distinct_on_fields:
        yield from queryset.distinct(*distinct_fields)
        return
    seen: set[tuple[Any, ...]] = set()
    key_len = len(distinct_fields)
    for row in queryset.iterator(chunk_size=2000):
        key = row[:key_len]
        if key in seen:
            continue
        seen.add(key)
        yield row


def _eligible_analytics_accounts(
    workspace,
    account_rows: list[dict[str, Any]],
    enabled_list: list[str],
    now,
    *,
    suppress_multi_youtube: bool = True,
) -> tuple[list[dict[str, Any]], set[Any]]:
    """Return accounts passing profile.py eligibility + single-channel YouTube III.E.4 rules."""
    conn_status = SocialAccount.ConnectionStatus
    connected_youtube = sum(
        1 for acc in account_rows if acc["platform"] == "youtube" and acc["connection_status"] == conn_status.CONNECTED
    )

    eligible: list[dict[str, Any]] = []
    for acc in account_rows:
        # YouTube Policy III.E.4: never sum API metrics across multiple YouTube channels.
        if suppress_multi_youtube and acc["platform"] == "youtube" and connected_youtube > 1:
            continue
        if base_analytics_denial_reason(
            platform=acc["platform"],
            connection_status=acc["connection_status"],
            analytics_status=acc["analytics_status"],
            facebook_user_token_expires_at=acc["facebook_user_token_expires_at"],
            analytics_needs_reconnect=acc["analytics_needs_reconnect"],
            missing_scopes=acc["missing_scopes"],
            enabled_platforms=enabled_list,
            now=now,
        ):
            continue
        eligible.append(acc)

    # Batch-verify optional TikTok User Info stats grant per profile.py.
    tiktok_ok_ids: set[Any] = set()
    tiktok_candidates = [
        acc
        for acc in eligible
        if acc["platform"] == "tiktok" and (acc["token_expires_at"] is None or acc["token_expires_at"] > now)
    ]
    if tiktok_candidates:
        creds = resolve_platform_credentials("tiktok", workspace.organization_id)
        if creds.get("account_stats_enabled") is True and derive_is_configured("tiktok", creds):
            client_key = creds["client_key"]
            if "oauth_access_token" in tiktok_candidates[0]:
                tokens = {acc["id"]: acc["oauth_access_token"] for acc in tiktok_candidates}
            else:
                tokens = dict(
                    SocialAccount.objects.filter(pk__in=[acc["id"] for acc in tiktok_candidates]).values_list(
                        "pk", "oauth_access_token"
                    )
                )
            key_to_acc = {tiktok_grant_key(client_key, token): acc_id for acc_id, token in tokens.items() if token}
            if key_to_acc:
                valid_keys = set(
                    TikTokStatsGrant.objects.filter(pk__in=key_to_acc, expires_at__gt=now).values_list("pk", flat=True)
                )
                tiktok_ok_ids = {key_to_acc[k] for k in valid_keys}

    return eligible, tiktok_ok_ids


def _latest_post_metrics_by_platform(
    deliveries,
    history: Q,
    eligible_acc_ids: set[Any],
) -> dict[str, dict[str, int | None]]:
    """Aggregate latest cumulative snapshots for PUBLISHED posts within ``history``."""
    if not eligible_acc_ids:
        return {}
    published_ids = deliveries.filter(
        Q(status=PlatformPost.Status.PUBLISHED) & history,
        social_account_id__in=eligible_acc_ids,
    ).values("pk")
    qs = (
        PostInsightsSnapshot.objects.filter(
            platform_post_id__in=published_ids,
            metric_key__in=_ALL_POST_METRIC_KEYS,
        )
        .order_by("platform_post_id", "metric_key", "-date")
        .values_list("platform_post_id", "metric_key", "platform_post__social_account__platform", "value")
    )
    per_post: dict[Any, tuple[str, dict[str, float]]] = {}
    for post_id, metric_key, raw_platform, value in _latest_distinct_values(qs, ("platform_post_id", "metric_key")):
        entry = per_post.get(post_id)
        if entry is None:
            per_post[post_id] = (raw_platform, {metric_key: float(value)})
        else:
            entry[1][metric_key] = float(value)

    totals: dict[str, dict[str, float]] = defaultdict(lambda: {"views": 0.0, "likes": 0.0, "comments": 0.0})
    seen_flags: dict[str, set[str]] = defaultdict(set)
    for raw_platform, metrics in per_post.values():
        allowed = set(PLATFORM_METRICS.get(raw_platform, ()))
        if not allowed:
            continue
        cid = canonical_platform(raw_platform)
        for field, keys in (("views", _VIEW_KEYS), ("likes", _LIKE_KEYS), ("comments", _COMMENT_KEYS)):
            for key in keys:
                if key in allowed and key in metrics:
                    totals[cid][field] += metrics[key]
                    seen_flags[cid].add(field)
                    break

    return {
        cid: {
            field: int(round(totals[cid][field])) if field in seen_flags[cid] else None
            for field in ("views", "likes", "comments")
        }
        for cid in seen_flags
    }


def _followers_by_account(
    eligible_accounts: list[dict[str, Any]],
    tiktok_ok_ids: set[Any],
    now,
) -> dict[Any, int]:
    """Verified follower/subscriber total per account matching profile.py:113-146.

    AccountInsightsSnapshot(metric_key="subscribers") on YouTube stores daily
    subscribersGained, never total subscribers, so YouTube reads strictly
    SocialAccount.follower_count > 0.
    """
    follower_accs = [
        acc for acc in eligible_accounts if acc["platform"] in PROFILE_FOLLOWER_PLATFORMS or acc["id"] in tiktok_ok_ids
    ]
    if not follower_accs:
        return {}

    tik_ids = [acc["id"] for acc in follower_accs if acc["platform"] == "tiktok"]
    snap_ids = [acc["id"] for acc in follower_accs if acc["platform"] in PROFILE_FOLLOWER_PLATFORMS - {"youtube"}]
    snap_by_acc: dict[Any, int] = {}
    if tik_ids or snap_ids:
        scope_q = Q(pk__in=[])
        if tik_ids:
            scope_q |= Q(social_account_id__in=tik_ids, metric_key="followers", raw=TIKTOK_TOTALS_SOURCE, value__gte=0)
        if snap_ids:
            scope_q |= Q(
                social_account_id__in=snap_ids,
                metric_key__in=("followers", "follower_count"),
                value__gt=0,
            )
        snap_qs = (
            AccountInsightsSnapshot.objects.filter(
                scope_q,
                errors={},
                captured_at__lte=now,
                value=Floor("value"),
                value__lt=1 << 53,
            )
            .order_by("social_account_id", "-date", "-captured_at", "-pk")
            .values_list("social_account_id", "value")
        )
        for acc_id, value in _latest_distinct_values(snap_qs, ("social_account_id",)):
            snap_by_acc[acc_id] = int(value)

    result: dict[Any, int] = {}
    for acc in follower_accs:
        acc_id = acc["id"]
        snap_val = snap_by_acc.get(acc_id)
        if acc["platform"] == "tiktok":
            if snap_val is not None:
                result[acc_id] = snap_val
            continue
        if snap_val is not None:
            result[acc_id] = snap_val
        elif (acc["follower_count"] or 0) > 0:
            result[acc_id] = int(acc["follower_count"])
    return result


def _followers_by_platform(
    eligible_accounts: list[dict[str, Any]],
    tiktok_ok_ids: set[Any],
    now,
) -> dict[str, int]:
    """Sum verified per-account follower totals by canonical platform."""
    per_account = _followers_by_account(eligible_accounts, tiktok_ok_ids, now)
    totals: dict[str, int] = defaultdict(int)
    measured: set[str] = set()
    for acc in eligible_accounts:
        val = per_account.get(acc["id"])
        if val is not None:
            cid = canonical_platform(acc["platform"])
            totals[cid] += val
            measured.add(cid)
    return {cid: totals[cid] for cid in measured}


def enrich_account_list_metrics(
    workspace,
    accounts: list[SocialAccount],
    permissions: dict[str, bool],
    now=None,
) -> None:
    """Attach O(1) ``published_posts_count`` and ``display_followers`` onto SocialAccount rows."""
    if not accounts:
        return
    pub_counts = dict(
        PlatformPost.objects.filter(
            post__workspace_id=workspace.pk,
            social_account_id__in=[a.pk for a in accounts],
            status=PlatformPost.Status.PUBLISHED,
        )
        .values("social_account_id")
        .annotate(c=Count("pk"))
        .values_list("social_account_id", "c")
    )
    follower_map: dict[Any, str | None] = {}
    if permissions.get("view_analytics"):
        now = now or timezone.now()
        rows = [
            {
                "id": acc.pk,
                "platform": acc.platform,
                "connection_status": acc.connection_status,
                "token_expires_at": acc.token_expires_at,
                "analytics_needs_reconnect": acc.analytics_needs_reconnect,
                "missing_scopes": acc.missing_scopes,
                "analytics_status": acc.analytics_status,
                "facebook_user_token_expires_at": acc.facebook_user_token_expires_at,
                "follower_count": acc.follower_count,
                "oauth_access_token": acc.oauth_access_token,
            }
            for acc in accounts
        ]
        enabled_list = AnalyticsPlatformConfig.enabled_platforms()
        eligible, tiktok_ok_ids = _eligible_analytics_accounts(
            workspace, rows, enabled_list, now, suppress_multi_youtube=False
        )
        follower_map = {
            acc_id: _fmt_compact(val) for acc_id, val in _followers_by_account(eligible, tiktok_ok_ids, now).items()
        }
    for acc in accounts:
        row: Any = acc
        row.published_posts_count = pub_counts.get(acc.pk, 0)
        row.display_followers = follower_map.get(acc.pk)


def _build_channels_and_deck(
    workspace,
    account_rows: list[dict[str, Any]],
    delivery_rows: list[dict[str, Any]],
    deliveries,
    history: Q,
    *,
    can_view_analytics: bool,
    zone: ZoneInfo,
    now,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    conn_status = SocialAccount.ConnectionStatus

    connected_counts: dict[str, int] = defaultdict(int)
    error_cids: set[str] = set()
    expiring_cids: set[str] = set()
    account_cids: set[str] = set()
    for acc in account_rows:
        cid = canonical_platform(acc["platform"])
        account_cids.add(cid)
        st = acc["connection_status"]
        if st == conn_status.CONNECTED:
            connected_counts[cid] += 1
        elif st == conn_status.ERROR:
            error_cids.add(cid)
        elif st == conn_status.TOKEN_EXPIRING:
            expiring_cids.add(cid)

    def _health(cid: str) -> str:
        if cid in error_cids:
            return "error"
        if cid in expiring_cids:
            return "expiring"
        return "healthy" if connected_counts[cid] > 0 else "ready"

    raw_visible = PlatformVisibility.visible_choices(workspace.organization_id)
    visible_cids = list(dict.fromkeys(canonical_platform(p) for p, _ in raw_visible))
    visible_cids.sort(key=lambda cid: (_ORDER_RANK.get(cid, len(_CANONICAL_ORDER)), cid))
    supported_channels: list[dict[str, Any]] = [
        {
            "id": cid,
            "name": platform_brand_label(cid),
            "connected": connected_counts[cid] > 0,
            "accounts": connected_counts[cid],
            "health": _health(cid),
        }
        for cid in visible_cids
    ]

    deliv_by_cid: dict[str, dict[str, Any]] = {}
    for row in delivery_rows:
        cid = canonical_platform(row["social_account__platform"])
        bucket = deliv_by_cid.setdefault(cid, {"posts_published": 0, "posts_scheduled": 0, "next_slot": None})
        bucket["posts_published"] += row["published"]
        bucket["posts_scheduled"] += row["scheduled"]
        slot = row["next_slot"]
        if slot is not None and (bucket["next_slot"] is None or slot < bucket["next_slot"]):
            bucket["next_slot"] = slot

    post_metrics: dict[str, dict[str, int | None]] = {}
    followers: dict[str, int] = {}
    if can_view_analytics and account_rows:
        enabled_list = AnalyticsPlatformConfig.enabled_platforms()
        eligible_accs, tiktok_ok_ids = _eligible_analytics_accounts(workspace, account_rows, enabled_list, now)
        if delivery_rows:
            post_metrics = _latest_post_metrics_by_platform(deliveries, history, {acc["id"] for acc in eligible_accs})
        followers = _followers_by_platform(eligible_accs, tiktok_ok_ids, now)

    active_cids = account_cids | set(deliv_by_cid)
    deck_cids = list(active_cids)
    if len(deck_cids) < 5:
        for ch in supported_channels:
            if ch["id"] not in active_cids:
                deck_cids.append(ch["id"])
                if len(deck_cids) >= 6:
                    break

    deck: list[dict[str, Any]] = []
    for cid in deck_cids:
        d = deliv_by_cid.get(cid)
        m = post_metrics.get(cid)
        next_slot = d["next_slot"] if d else None
        fol = followers.get(cid)
        views = m["views"] if m else None
        likes = m["likes"] if m else None
        comments = m["comments"] if m else None
        deck.append(
            {
                "id": cid,
                "name": platform_brand_label(cid),
                "connected": connected_counts[cid] > 0,
                "accounts": connected_counts[cid],
                "health": _health(cid),
                "posts_published": d["posts_published"] if d else 0,
                "posts_scheduled": d["posts_scheduled"] if d else 0,
                "followers": fol,
                "followers_fmt": _fmt_compact(fol),
                "views": views,
                "views_fmt": _fmt_int(views),
                "likes": likes,
                "likes_fmt": _fmt_int(likes),
                "comments": comments,
                "comments_fmt": _fmt_int(comments),
                "share_pct": 0.0,
                "next_slot_display": next_slot.astimezone(zone).strftime("%m-%d %H:%M") if next_slot else None,
            }
        )

    # First-party Studio activity share only (never blend YouTube or other API views).
    total_volume = sum(card["posts_published"] + card["posts_scheduled"] for card in deck)
    total_accounts = sum(card["accounts"] for card in deck)
    for card in deck:
        if total_volume > 0:
            card["share_pct"] = round((card["posts_published"] + card["posts_scheduled"]) / total_volume * 100.0, 1)
        elif total_accounts > 0:
            card["share_pct"] = round(card["accounts"] / total_accounts * 100.0, 1)

    deck.sort(
        key=lambda c: (
            0 if c["connected"] else 1,
            -(c["posts_published"] + c["posts_scheduled"]),
            -c["accounts"],
            _ORDER_RANK.get(c["id"], len(_CANONICAL_ORDER)),
            c["id"],
        )
    )
    return supported_channels, deck


def _billing_summary(request):
    # Billing is optional. Registered billing plugins read existing rows only.
    return get_context("dashboard_billing", request) or None


def home_context(request):
    user = request.user
    membership = request.workspace_membership
    ctx: dict[str, Any] = {
        "email_verified": EmailAddress.objects.filter(user=user, email__iexact=user.email, verified=True).exists(),
        "display_tz": "UTC",
    }
    if not membership:
        return ctx

    workspace = membership.workspace
    try:
        zone = ZoneInfo(workspace.effective_timezone or "UTC")
    except (ValueError, ZoneInfoNotFoundError):
        zone = ZoneInfo("UTC")

    now = timezone.now()
    perms = membership.effective_permissions
    can_view_analytics = bool(perms.get("view_analytics"))
    channels = SocialAccount.objects.for_workspace(workspace.pk)
    if perms.get("manage_social_accounts"):
        ctx["expired_count"] = SocialAccount.expired_connections(workspace.pk).count()

    account_fields = [
        "id",
        "platform",
        "connection_status",
        "token_expires_at",
        "analytics_needs_reconnect",
        "missing_scopes",
        "analytics_status",
        "facebook_user_token_expires_at",
    ]
    if can_view_analytics:
        account_fields.append("follower_count")
    account_rows = list(channels.values(*account_fields))

    deliveries = PlatformPost.objects.filter(post__workspace=workspace, social_account__workspace=workspace)
    period = history_period(request)
    history = history_filter(period, zone)
    status = PlatformPost.Status

    # A single post can have a different state on each connected account.
    delivery_rows = list(
        deliveries.annotate(effective_at=Coalesce("scheduled_at", "post__scheduled_at"))
        .values("social_account__platform")
        .annotate(
            draft=Count("pk", filter=Q(status=status.DRAFT)),
            scheduled=Count("pk", filter=Q(status=status.SCHEDULED)),
            published=Count("pk", filter=Q(status=status.PUBLISHED) & history),
            failed=Count("pk", filter=Q(status=status.FAILED) & history),
            next_slot=Min("effective_at", filter=Q(status=status.SCHEDULED, effective_at__gte=now)),
        )
    )
    counts = {key: sum(row[key] for row in delivery_rows) for key in ("draft", "scheduled", "published", "failed")}
    upcoming = (
        deliveries.filter(status=status.SCHEDULED)
        .annotate(effective_at=Coalesce("scheduled_at", "post__scheduled_at"))
        .filter(effective_at__gte=now)
        .select_related("social_account")
        .only("pk", "social_account__account_name", "social_account__platform")
        .order_by("effective_at", "pk")[:3]
    )
    supported_channels, deck_platforms = _build_channels_and_deck(
        workspace,
        account_rows,
        delivery_rows,
        deliveries,
        history,
        can_view_analytics=can_view_analytics,
        zone=zone,
        now=now,
    )
    connected = sum(1 for acc in account_rows if acc["connection_status"] == SocialAccount.ConnectionStatus.CONNECTED)

    return {
        **ctx,
        "display_tz": zone.key,
        "home_role": membership.get_workspace_role_display(),
        "home_custom_role": membership.custom_role,
        "connected": connected,
        "counts": counts,
        "history_period": period,
        "upcoming": upcoming,
        "home_billing": _billing_summary(request),
        "supported_channels": supported_channels,
        "deck_platforms": deck_platforms,
    }
