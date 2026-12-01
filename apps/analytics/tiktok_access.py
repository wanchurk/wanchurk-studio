"""Positive evidence for the optional TikTok account read, shared by web and worker."""

import logging
from datetime import timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.crypto import salted_hmac

from providers.tiktok import ACCOUNT_STATS_SCOPE, stats_app_enabled
from providers.types import OAuthTokens

from .models import AccountInsightsSnapshot, TikTokStatsGrant

logger = logging.getLogger(__name__)
SOURCE = {"source": "tiktok_user_info_v2", "classification": "account_total"}


def _key(client_key: str, access_token: str) -> str:
    # An opaque receipt, never a second copy of a usable bearer credential.
    return salted_hmac(f"analytics.tiktok.stats:{client_key}", access_token, algorithm="sha256").hexdigest()


def record_token_scopes(client_key: str, tokens: OAuthTokens, *, enabled: bool) -> None:
    """Only TikTok's token response establishes consent, never the scopes requested."""
    key = _key(client_key, tokens.access_token)
    now = timezone.now()
    scope = tokens.scope
    scopes = {s.strip() for s in scope.split(",")} if isinstance(scope, str) else set()
    ttl = tokens.expires_in
    if enabled and ACCOUNT_STATS_SCOPE in scopes and type(ttl) is int and ttl > 0:
        TikTokStatsGrant.objects.filter(expires_at__lte=now).delete()
        TikTokStatsGrant.objects.update_or_create(pk=key, defaults={"expires_at": now + timedelta(seconds=ttl)})
        return
    # A fresh authorization/rotation may return the same access token with a
    # smaller grant or no scope information. Neither inherits an old positive.
    TikTokStatsGrant.objects.filter(Q(pk=key) | Q(expires_at__lte=now)).delete()


def _current_grant(client_key: str, access_token: str):
    return TikTokStatsGrant.objects.filter(pk=_key(client_key, access_token), expires_at__gt=timezone.now())


def has_stats_grant(client_key: str, access_token: str) -> bool:
    return _current_grant(client_key, access_token).exists()


def forget_stats_grant(client_key: str, access_token: str) -> None:
    TikTokStatsGrant.objects.filter(pk=_key(client_key, access_token)).delete()


def _active_connection(account) -> bool:
    return (
        account.connection_status == account.ConnectionStatus.CONNECTED
        and not account.analytics_needs_reconnect
        and (account.token_expires_at is None or account.token_expires_at > timezone.now())
    )


def sync_account_totals(account, provider, access_token: str | None, *, force: bool) -> None:
    """Capture now, never backdate counts or send them through the period/growth path."""
    from apps.credentials.models import resolve_platform_credentials
    from apps.social_accounts.models import SocialAccount

    from .services import analytics_availability
    from .tasks import _account_metrics_to_dict, _write_account_snapshot

    if not access_token or not provider.account_stats_enabled or not _active_connection(account):
        return
    now = timezone.now()
    today = AccountInsightsSnapshot.objects.filter(social_account=account, date=now.date(), raw=SOURCE)
    if not force and today.exists():
        return
    try:
        metrics = provider.get_account_metrics(access_token, (now, now))
    except Exception as exc:
        # This read is optional. An upstream outage (including error text
        # mentioning permissions) is not a reason to stop video analytics.
        logger.warning("TikTok account statistics unavailable for %s (%s)", account.pk, type(exc).__name__)
        return
    totals = _account_metrics_to_dict(metrics, "tiktok")
    if not totals:
        return
    with transaction.atomic():
        # Reconnect/disconnect may have won during HTTP. Follow refresh's
        # account-then-grant lock order; never hold either lock over HTTP.
        current = (
            SocialAccount.objects.select_related("workspace")
            .select_for_update(of=("self",))
            .only(
                "workspace__organization_id",
                "oauth_access_token",
                "connection_status",
                "analytics_needs_reconnect",
                "token_expires_at",
            )
            .filter(pk=account.pk)
            .first()
        )
        if not current or not _active_connection(current) or current.oauth_access_token != access_token:
            return
        # An organization can switch OAuth apps or disable collection while
        # the request is in flight, without changing this account's token.
        client_key = provider.credentials["client_key"]
        effective = resolve_platform_credentials("tiktok", current.workspace.organization_id)
        if (
            not stats_app_enabled(effective)
            or effective["client_key"] != client_key
            or analytics_availability("tiktok") is not None
        ):
            return
        grant = _current_grant(client_key, access_token)
        if grant.select_for_update().exists():
            _write_account_snapshot(account, totals, timezone.now().date(), raw=SOURCE)
