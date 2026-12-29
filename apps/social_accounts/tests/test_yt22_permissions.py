from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import pytest

from apps.social_accounts.error_messages import (
    RECONNECT_MESSAGE,
    friendly_first_comment_error,
    friendly_health_check_error,
    friendly_publish_error,
    is_credential_rejection,
    profile_check_error,
)
from providers.exceptions import APIError, OAuthError, QuotaExceededError, TokenExpiredError
from providers.youtube import YouTubeProvider


@pytest.mark.parametrize("analytics", [False, True])
def test_minimal_actual_scope_request(analytics):
    provider = YouTubeProvider({"client_id": "example.apps.test"})
    provider.include_analytics_scopes = analytics
    url = provider.get_auth_url("https://studio.example/callback", "state")
    auth = parse_qs(urlsplit(url).query)
    scopes = ["youtube.force-ssl"]
    if analytics:
        scopes += ["youtube.readonly", "yt-analytics.readonly"]
    assert sorted(auth["scope"][0].split()) == sorted("https://www.googleapis.com/auth/" + name for name in scopes)
    assert auth["access_type"] == ["offline"]


@pytest.mark.parametrize("scope", ["https://www.googleapis.com/auth/youtube.readonly", "", None])
def test_incomplete_grant_rejected_without_exposing_response(scope):
    provider = YouTubeProvider({"client_id": "example.apps.test", "client_secret": "unused"})
    response = Mock()
    response.json.return_value = {"scope": scope, "access_token": "not-a-credential", "refresh_token": "never-show"}
    with patch.object(provider, "_request", return_value=response), pytest.raises(OAuthError) as exc:
        provider.exchange_code("example", "https://studio.example/callback")
    assert "permission" in str(exc.value).lower() and "never-show" not in str(exc.value)
    assert not exc.value.raw_response


def test_accepted_minimal_grant():
    provider = YouTubeProvider({"client_id": "example.apps.test", "client_secret": "unused"})
    provider.include_analytics_scopes = False
    response = Mock()
    response.json.return_value = {
        "scope": "https://www.googleapis.com/auth/youtube.force-ssl",
        "access_token": "unused",
    }
    with patch.object(provider, "_request", return_value=response):
        assert provider.exchange_code("example", "https://studio.example/callback").scope == response.json()["scope"]


@pytest.mark.parametrize(
    "show",
    [
        friendly_health_check_error,
        friendly_first_comment_error,
        friendly_publish_error,
        lambda exc: profile_check_error(exc, "youtube"),
    ],
)
def test_missing_youtube_permission_does_not_mean_expiration(show):
    exc = APIError(
        "private payload",
        status_code=403,
        platform="YouTube",
        raw_response={"error": {"errors": [{"reason": "insufficientPermissions"}]}},
    )
    message = show(exc).lower()
    assert "permission" in message and "channel" in message
    assert "expired" not in message and "private payload" not in message
    assert not is_credential_rejection(exc)


def test_only_youtube_permissions_change():
    assert friendly_health_check_error(APIError("forbidden", platform="Facebook", status_code=403)) == RECONNECT_MESSAGE
    assert friendly_health_check_error(TokenExpiredError("old", platform="YouTube")) == RECONNECT_MESSAGE
    assert (
        "permission"
        not in friendly_health_check_error(QuotaExceededError("quota", platform="YouTube", status_code=403)).lower()
    )
