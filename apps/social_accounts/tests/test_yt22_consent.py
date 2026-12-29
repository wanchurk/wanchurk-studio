from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from django.contrib.messages import get_messages
from django.urls import reverse
from django.utils import timezone

from apps.members.models import WorkspaceMembership
from apps.onboarding.models import ConnectionLink
from apps.social_accounts.models import AnalyticsPlatformConfig, SocialAccount
from apps.workspaces.models import Workspace
from providers.youtube import YouTubeProvider

pytestmark = pytest.mark.django_db


def test_public_privacy_terms(client):
    privacy = client.get(reverse("legal:privacy"))
    terms = client.get(reverse("legal:terms"))
    assert privacy.status_code == terms.status_code == 200
    content = privacy.content.decode()
    for needle in (
        "YouTube API Services",
        "https://policies.google.com/privacy",
        "https://security.google.com/settings/security/permissions",
        "/support/#deletion",
        "Limited Use",
        "7 calendar days",
        "30 calendar days",
        "does not delete",
        "/terms/api-services-user-data-policy",
    ):
        assert needle in content
    assert "https://www.youtube.com/t/terms" in terms.content.decode()


@pytest.fixture
def flow(client, org_owner, organization, user, settings):
    settings.PLATFORM_CREDENTIALS_FROM_ENV = {"youtube": {"client_id": "example.apps.test", "client_secret": "unused"}}
    ws = Workspace.objects.create(organization=organization, name="Approved workspace")
    WorkspaceMembership.objects.create(user=user, workspace=ws, workspace_role="owner")
    acct = SocialAccount.objects.create(
        workspace=ws,
        platform="youtube",
        account_platform_id="UCFiction",
        account_name="Keep me",
        connection_status="connected",
    )
    link = ConnectionLink.objects.create(workspace=ws, created_by=user, expires_at=timezone.now() + timedelta(days=1))
    client.force_login(user)
    return {
        "connect": reverse("social_accounts:connect", kwargs={"workspace_id": ws.pk}),
        "reconnect": reverse("social_accounts:reconnect", kwargs={"workspace_id": ws.pk, "account_id": acct.pk}),
        "invitation": reverse("onboarding:connection_oauth_start", kwargs={"token": link.token}),
    }


@pytest.mark.parametrize("entry", ["connect", "reconnect", "invitation"])
@pytest.mark.parametrize("analytics", [True, False])
def test_no_oauth_until_policy_accepted(client, flow, entry, analytics):
    if entry == "invitation":
        client.logout()
    AnalyticsPlatformConfig.objects.update_or_create(platform="youtube", defaults={"is_enabled": analytics})
    form = {"platform": "youtube"}
    url = flow[entry]
    page = client.post(url, form)
    assert page.status_code == 200
    body = page.content.decode()
    assert 'name="youtube_consent"' in body and "https://www.youtube.com/t/terms" in body and "/legal/privacy/" in body
    assert 'youtube_consent" checked' not in body
    assert client.post(url, {**form, "youtube_consent": ["yes", "no"]}).status_code == 200
    auth = client.post(url, {**form, "youtube_consent": "yes"})
    assert auth.status_code == 302 and urlsplit(auth.url).hostname == "accounts.google.com"
    scopes = parse_qs(urlsplit(auth.url).query)["scope"][0].split()
    assert len(scopes) == (3 if analytics else 1)
    assert not any(s.endswith("youtube.upload") for s in scopes)
    assert any(s.endswith("yt-analytics.readonly") for s in scopes) == analytics


def test_partial_grant_no_account_overwrite(client, flow):
    start = client.post(flow["reconnect"], {"platform": "youtube", "youtube_consent": "yes"})
    state = parse_qs(urlsplit(start.url).query)["state"][0]
    before = list(SocialAccount.objects.filter(platform="youtube").values())
    with patch.object(YouTubeProvider, "_request") as http, patch.object(YouTubeProvider, "get_profile") as profile:
        http.return_value.json.return_value = {
            "access_token": "not-stored",
            "scope": "https://www.googleapis.com/auth/youtube.readonly",
        }
        result = client.get(
            reverse("social_accounts:oauth_callback", kwargs={"platform": "youtube"}),
            {"code": "test-only", "state": state},
        )
        assert result.status_code == 302
        assert any("permission" in str(m).lower() for m in get_messages(result.wsgi_request))
        profile.assert_not_called()
    assert list(SocialAccount.objects.filter(platform="youtube").values()) == before


def test_reconnect_rejects_wrong_channel(client, flow):
    from providers.types import AccountProfile, OAuthTokens

    start = client.post(flow["reconnect"], {"platform": "youtube", "youtube_consent": "yes"})
    state = parse_qs(urlsplit(start.url).query)["state"][0]
    before = list(SocialAccount.objects.filter(platform="youtube").values())
    with (
        patch.object(YouTubeProvider, "exchange_code", return_value=OAuthTokens(access_token="synthetic")),
        patch.object(
            YouTubeProvider, "get_profile", return_value=AccountProfile(platform_id="UCother", name="Wrong channel")
        ),
    ):
        result = client.get(
            reverse("social_accounts:oauth_callback", kwargs={"platform": "youtube"}), {"code": "local", "state": state}
        )
        assert result.status_code == 302
        assert list(SocialAccount.objects.filter(platform="youtube").values()) == before
        assert any("channel" in str(m).lower() for m in get_messages(result.wsgi_request))


def test_google_error_does_not_log_or_expose_received_body():
    from providers.exceptions import OAuthError

    provider = YouTubeProvider({"client_id": "local", "client_secret": "unused"})
    with patch.object(provider, "_request") as http, pytest.raises(OAuthError) as err:
        http.return_value.json.return_value = {"error": "invalid_grant", "error_description": "do-not-print-this"}
        provider.refresh_token("unused")
    assert "do-not-print-this" not in str(err.value)
    assert err.value.raw_response.get("error") == "invalid_grant"


@pytest.mark.parametrize("entry", ["connect", "invitation"])
def test_empty_channel_cannot_be_bound(client, flow, entry):
    from providers.types import AccountProfile, OAuthTokens

    if entry == "invitation":
        client.logout()
    target = client.post(flow[entry], {"platform": "youtube", "youtube_consent": "yes"})
    query = parse_qs(urlsplit(target.url).query)
    url = urlsplit(query["redirect_uri"][0]).path
    with (
        patch.object(YouTubeProvider, "exchange_code", return_value=OAuthTokens(access_token="synthetic")),
        patch.object(YouTubeProvider, "get_profile", return_value=AccountProfile(platform_id="", name="Unknown")),
    ):
        result = client.get(url, {"code": "example", "state": query["state"][0]})
        assert result.status_code == 302
        assert not SocialAccount.objects.filter(platform="youtube", account_platform_id="").exists()


def test_new_channel_cannot_default_to_first_of_many():
    from providers.youtube import YouTubePermissionError

    provider = YouTubeProvider({})
    with patch.object(provider, "_request") as http, pytest.raises(YouTubePermissionError):
        http.return_value.json.return_value = {"items": [{"id": "UCfirst"}, {"id": "UCsecond"}]}
        provider.get_profile("unused")


@pytest.mark.parametrize("entry", ["connect", "reconnect", "invitation"])
@pytest.mark.parametrize("before_enabled", [True, False])
def test_analytics_changed_between_consent_and_callback_cannot_replace_channel(client, flow, entry, before_enabled):
    if entry == "invitation":
        client.logout()
    AnalyticsPlatformConfig.objects.update_or_create(platform="youtube", defaults={"is_enabled": before_enabled})
    start = client.post(flow[entry], {"platform": "youtube", "youtube_consent": "yes"})
    query = parse_qs(urlsplit(start.url).query)
    orig = list(SocialAccount.objects.filter(platform="youtube").values())
    AnalyticsPlatformConfig.objects.filter(platform="youtube").update(is_enabled=not before_enabled)
    with patch.object(YouTubeProvider, "exchange_code", side_effect=AssertionError("unexpected exchange")) as exchange:
        result = client.get(urlsplit(query["redirect_uri"][0]).path, {"code": "local", "state": query["state"][0]})
    assert result.status_code == 302
    exchange.assert_not_called()
    assert list(SocialAccount.objects.filter(platform="youtube").values()) == orig


@pytest.mark.parametrize("multi", [True, False])
def test_reconnect_requires_one_unambiguous_identity(client, flow, multi):
    from unittest.mock import Mock

    from providers.types import OAuthTokens

    start = client.post(flow["reconnect"], {"platform": "youtube", "youtube_consent": "yes"})
    query = parse_qs(urlsplit(start.url).query)
    before = list(SocialAccount.objects.filter(platform="youtube").values())
    out = Mock()
    out.json.return_value = {"items": [{"id": "UCFiction", "snippet": {"title": "Overwritten"}}]}
    if multi:
        out.json.return_value["items"].append({"id": "UCother"})
    else:
        out.json.return_value["nextPageToken"] = "another-page"
    with (
        patch.object(YouTubeProvider, "exchange_code", return_value=OAuthTokens(access_token="synthetic")),
        patch.object(YouTubeProvider, "_request", return_value=out),
        patch("apps.social_accounts.views._create_or_update_account") as create,
    ):
        result = client.get(urlsplit(query["redirect_uri"][0]).path, {"code": "local", "state": query["state"][0]})
    assert result.status_code == 302
    create.assert_not_called()
    assert list(SocialAccount.objects.filter(platform="youtube").values()) == before


def test_single_channel_reconnect_is_accepted(client, flow):
    from unittest.mock import Mock

    from providers.types import OAuthTokens

    start = client.post(flow["reconnect"], {"platform": "youtube", "youtube_consent": "yes"})
    query = parse_qs(urlsplit(start.url).query)
    result = Mock()
    result.json.return_value = {"items": [{"id": "UCFiction", "snippet": {"title": "New"}}]}
    with (
        patch.object(YouTubeProvider, "exchange_code", return_value=OAuthTokens(access_token="synthetic")),
        patch.object(YouTubeProvider, "_request", return_value=result),
        patch("apps.social_accounts.views._create_or_update_account") as create,
    ):
        client.get(urlsplit(query["redirect_uri"][0]).path, {"code": "local", "state": query["state"][0]})
    create.assert_called_once()


@pytest.mark.parametrize("refresh", [True, False])
def test_token_endpoint_http_errors_sanitised_at_transport(refresh, caplog):
    import httpx

    from apps.social_accounts.youtube_compliance import permanent_grant_rejection
    from providers.exceptions import OAuthError, ProviderError
    from providers.youtube import TOKEN_URL

    provider = YouTubeProvider({"client_id": "local", "client_secret": "unused"})
    response = httpx.Response(
        400,
        request=httpx.Request("POST", TOKEN_URL),
        json={"error": "invalid_grant", "error_description": "fixture-private-note"},
    )
    with patch.object(httpx.Client, "request", return_value=response) as request, pytest.raises(ProviderError) as err:
        if refresh:
            provider.refresh_token("unused")
        else:
            provider.exchange_code("local", "https://example.invalid/")
    request.assert_called_once()
    assert "fixture-private-note" not in (caplog.text + str(err.value) + repr(err.value.raw_response))
    assert isinstance(err.value, OAuthError)
    assert permanent_grant_rejection(err.value) is refresh
