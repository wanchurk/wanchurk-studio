"""Instagram API with Instagram Login provider.

Supports Professional Instagram accounts (Business or Creator) via the
Instagram Login OAuth flow — distinct from the Facebook-Login path used by
``InstagramProvider``. No linked Facebook Page is required.

Personal (non-Professional) Instagram accounts have no API access since
the Basic Display API was retired on 2024-12-04. Users must convert their
account to Professional before connecting.

Docs: https://developers.facebook.com/docs/instagram-platform/instagram-api-with-instagram-login
"""

from __future__ import annotations

import logging
from datetime import datetime
from urllib.parse import urlencode

from .exceptions import APIError, OAuthError, ProviderError
from .instagram import _InstagramGraphProvider
from .instagram_pages import InstagramPages
from .instagram_poll import InstagramRead, read_messages
from .meta_comments import fetch_instagram_comments
from .meta_messaging import (
    InstagramMessageBatch,
    build_send_payload,
    dm_extra,
    require_message_id,
    resolve_recipient_id,
    validate_instagram_text,
)
from .types import AccountProfile, InboxMessage, OAuthTokens, RateLimitConfig, ReplyResult

logger = logging.getLogger(__name__)

AUTH_URL = "https://www.instagram.com/oauth/authorize"
TOKEN_URL = "https://api.instagram.com/oauth/access_token"
GRAPH_HOST = "https://graph.instagram.com"
API_BASE = f"{GRAPH_HOST}/v25.0"
# Subscribed on the Instagram account itself — this flow has no Facebook Page.
INSTAGRAM_LOGIN_WEBHOOK_FIELDS = ["comments", "messages"]


class InstagramLoginProvider(_InstagramGraphProvider):
    """Instagram API provider using Instagram Login (OAuth 2.0).

    Authenticates Professional (Business or Creator) Instagram accounts
    directly through Instagram, without requiring a linked Facebook Page.
    """

    _api_base = API_BASE
    _profile_fields_param = "user_id,username,name,profile_picture_url,followers_count,media_count"

    @property
    def platform_name(self) -> str:
        return "Instagram (Direct)"

    @property
    def required_scopes(self) -> list[str]:
        return [
            "instagram_business_basic",
            "instagram_business_content_publish",
            "instagram_business_manage_comments",
            "instagram_business_manage_messages",
            # Required for the `/insights` endpoints, and requested
            # unconditionally rather than through ``analytics_only_scopes``.
            # An OAuth grant is frozen at connect time while the
            # AnalyticsPlatformConfig toggle it was gated on can flip
            # afterwards, so gating it minted tokens that could never read
            # insights once analytics was switched on — the account had to be
            # reconnected, with nothing but an empty page to say so. Mirrors
            # providers/instagram.py, which has always asked for
            # instagram_manage_insights on the Facebook-Page path.
            "instagram_business_manage_insights",
        ]

    @property
    def rate_limits(self) -> RateLimitConfig:
        return RateLimitConfig(
            requests_per_hour=200,
            requests_per_day=5000,
            publish_per_day=100,
        )

    # -- OAuth --

    def get_auth_url(self, redirect_uri: str, state: str, code_verifier: str | None = None) -> str:
        params = {
            "client_id": self.credentials["client_id"],
            "redirect_uri": redirect_uri,
            "state": state,
            "scope": ",".join(self.required_scopes),
            "response_type": "code",
            "enable_fb_login": "0",
            "force_authentication": "1",
        }
        return f"{AUTH_URL}?{urlencode(params)}"

    def exchange_code(self, code: str, redirect_uri: str, code_verifier: str | None = None) -> OAuthTokens:
        # Instagram Login requires multipart/form-data, not urlencoded.
        fields = {
            "client_id": self.credentials["client_id"],
            "client_secret": self.credentials["client_secret"],
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
        }
        resp = self._request(
            "POST",
            TOKEN_URL,
            files={k: (None, v) for k, v in fields.items()},
        )
        body = resp.json()
        short_lived_token = body.get("access_token")
        logger.info(
            "IG-Login step 1: status=%s keys=%s user_id=%s token=%s len=%d",
            resp.status_code,
            sorted(body.keys()),
            body.get("user_id"),
            (short_lived_token[:6] + "...") if short_lived_token else None,
            len(short_lived_token) if short_lived_token else 0,
        )
        if not short_lived_token:
            raise OAuthError(
                f"Instagram token exchange failed: {body}",
                platform=self.platform_name,
                raw_response=body,
            )

        # Exchange short-lived token (~1 hour) for long-lived token (~60 days)
        return self._exchange_for_long_lived_token(short_lived_token)

    def _exchange_for_long_lived_token(self, short_lived_token: str) -> OAuthTokens:
        url = f"{GRAPH_HOST}/access_token"
        logger.info(
            "IG-Login step 2: GET %s client_id=%s token=%s",
            url,
            self.credentials.get("client_id"),
            short_lived_token[:6] + "...",
        )
        resp = self._request(
            "GET",
            url,
            params={
                "grant_type": "ig_exchange_token",
                "client_id": self.credentials["client_id"],
                "client_secret": self.credentials["client_secret"],
                "access_token": short_lived_token,
            },
        )
        body = resp.json()
        if "access_token" not in body:
            raise OAuthError(
                f"Instagram long-lived token exchange failed: {body}",
                platform=self.platform_name,
                raw_response=body,
            )
        token = body["access_token"]
        return OAuthTokens(
            access_token=token,
            # Instagram Login uses the access token itself for refresh
            refresh_token=token,
            expires_in=body.get("expires_in"),
            token_type=body.get("token_type", "Bearer"),
            raw_response=body,
        )

    def refresh_token(self, refresh_token: str) -> OAuthTokens:
        """Refresh a long-lived Instagram token.

        Instagram Login uses the access token itself for refresh - there is
        no separate refresh token.
        """
        resp = self._request(
            "GET",
            f"{GRAPH_HOST}/refresh_access_token",
            params={
                "grant_type": "ig_refresh_token",
                "access_token": refresh_token,
            },
        )
        body = resp.json()
        if "access_token" not in body:
            raise OAuthError(
                f"Instagram token refresh failed: {body}",
                platform=self.platform_name,
                raw_response=body,
            )
        token = body["access_token"]
        return OAuthTokens(
            access_token=token,
            refresh_token=token,
            expires_in=body.get("expires_in"),
            token_type=body.get("token_type", "Bearer"),
            raw_response=body,
        )

    # -- Profile --

    def get_profile(self, access_token: str) -> AccountProfile:
        resp = self._request(
            "GET",
            f"{API_BASE}/me",
            access_token=access_token,
            params={
                "fields": "user_id,username,name,profile_picture_url,followers_count,media_count,biography",
            },
        )
        data = resp.json()
        return AccountProfile(
            platform_id=str(data.get("user_id", data.get("id", ""))),
            name=data.get("name", data.get("username", "")),
            handle=data.get("username"),
            avatar_url=data.get("profile_picture_url"),
            follower_count=data.get("followers_count", 0),
            extra=data,
        )

    # -- Inbox --

    def get_messages(
        self, access_token: str, since: datetime | None = None, *, poll: InstagramRead | None = None
    ) -> list[InboxMessage]:
        return read_messages(
            (("dm", self._fetch_direct_messages), ("comment", self._fetch_media_comments)), access_token, since, poll
        )

    def _fetch_media_comments(self, access_token: str, since: datetime | None = None) -> list[InboxMessage]:
        """Poll comments on the account's recent media.

        The ``comments`` webhook is the fast path, but an account whose
        subscription never took would otherwise never see a comment and have no
        way to backfill.
        """
        return fetch_instagram_comments(
            self._request,
            platform=self.platform_name,
            host=API_BASE,
            media_url=f"{API_BASE}/me/media",
            access_token=access_token,
            since=since,
            owner_id=str(self.credentials.get("ig_user_id") or ""),
            owner_handle=str(self.credentials.get("account_handle") or ""),
        )

    def _fetch_direct_messages(self, access_token: str, since: datetime | None = None) -> list[InboxMessage]:
        params: dict = {"fields": "id,participants,messages{id,message,from,created_time,attachments}"}
        if since:
            params["since"] = int(since.timestamp())
        own_id = str(self.credentials.get("ig_user_id", ""))
        messages = InstagramMessageBatch()
        pages = InstagramPages(self._request, API_BASE, access_token, messages, channel="dm", owner=own_id)
        response = None
        if not pages.saved:
            response = self._request(
                "GET",
                f"{API_BASE}/me/conversations",
                access_token=access_token,
                params=params,
            ).json()
            if not isinstance(response.get("data"), list):
                raise ValueError("Invalid conversation page")
        for msg, convo, _ in pages.records(response):
            sender = msg.get("from", {})
            sender_id = str(sender.get("id", ""))
            # A conversation contains both sides. Without this the account's
            # own replies come back on the next poll as fresh inbound DMs,
            # re-notifying the team and restarting their SLA clock.
            if own_id and sender_id == own_id:
                continue
            messages.append(
                InboxMessage(
                    platform_message_id=msg["id"],
                    sender_id=sender_id,
                    sender_name=sender.get("name", sender.get("username", "")),
                    text=msg.get("message", ""),
                    timestamp=datetime.fromisoformat(msg["created_time"].replace("+0000", "+00:00")),
                    message_type="dm",
                    # sender_id is the IGSID the messaging endpoint replies to.
                    extra=dm_extra(msg, sender_id=sender_id, conversation_id=convo["id"]),
                )
            )
        return messages

    def reply_to_message(
        self,
        access_token: str,
        message_id: str,
        text: str,
        extra: dict | None = None,
        *,
        human_agent: bool = False,
    ) -> ReplyResult:
        """Send a DM reply addressed to the sender's IGSID."""
        igsid = resolve_recipient_id(extra)
        if not igsid:
            raise APIError(
                "Cannot send the reply: no Instagram-scoped ID for the recipient. "
                "The original message is missing its sender details.",
                platform=self.platform_name,
            )

        validate_instagram_text(text, platform=self.platform_name)
        payload = build_send_payload(igsid, text, human_agent=human_agent)

        resp = self._request(
            "POST",
            f"{API_BASE}/me/messages",
            access_token=access_token,
            json=payload,
        )
        data = resp.json()
        return ReplyResult(platform_message_id=require_message_id(data, platform=self.platform_name), extra=data)

    # -- Webhooks & token management --

    def subscribe_webhooks(self, access_token: str, account_id: str) -> bool:
        """Subscribe this app to the Instagram account's webhooks.

        The Instagram-login path subscribes the IG account directly — there is
        no Facebook Page in this flow — so ``account_id`` is unused and we
        address ``me`` with the account's own token.
        """
        resp = self._request(
            "POST",
            f"{API_BASE}/me/subscribed_apps",
            access_token=access_token,
            params={"subscribed_fields": ",".join(INSTAGRAM_LOGIN_WEBHOOK_FIELDS)},
        )
        return bool(resp.json().get("success"))

    def unsubscribe_webhooks(self, access_token: str, account_id: str) -> bool:
        resp = self._request(
            "DELETE",
            f"{API_BASE}/me/subscribed_apps",
            access_token=access_token,
        )
        return bool(resp.json().get("success"))

    def revoke_token(self, access_token: str) -> bool:
        """Revoke this app's grant on the connected Instagram account.

        Safe to do per-account here, unlike the Facebook-Page providers: this
        flow's token belongs to the Instagram account itself, so revoking it
        severs nothing else. It also restores the full permission dialog on the
        next connect, rather than the abbreviated "continue sharing?" prompt.
        """
        try:
            self._request(
                "DELETE",
                f"{API_BASE}/me/permissions",
                access_token=access_token,
            )
            return True
        except ProviderError:
            # Not just APIError: a 429 raises RateLimitError and an expired
            # grant raises TokenExpiredError, neither of which subclasses it.
            # Disconnect must proceed regardless of why revocation failed.
            logger.warning("Failed to revoke Instagram token")
            return False
