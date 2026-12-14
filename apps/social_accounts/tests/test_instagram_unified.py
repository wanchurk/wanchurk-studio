"""Unified Login: use the app-bound config and preserve both legacy routes."""

from urllib.parse import parse_qs, urlsplit

import pytest
from django.urls import reverse

from apps.members.models import OrgMembership, WorkspaceMembership
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace


@pytest.fixture
def launch(db, client, user, organization, settings):
    workspace = Workspace.objects.create(organization=organization, name="Test")
    OrgMembership.objects.create(user=user, organization=organization, org_role="owner")
    WorkspaceMembership.objects.create(user=user, workspace=workspace, workspace_role="manager")
    client.force_login(user)
    settings.UI_LANGUAGE = "en"
    settings.PLATFORM_INSTAGRAM_UNIFIED_CONFIG_ID = "703301"
    settings.PLATFORM_CREDENTIALS_FROM_ENV = {
        key: {"app_id": "5001", "app_secret": "fake-secret"} for key in ("facebook", "instagram")
    }
    return workspace, reverse("social_accounts:connect", args=[workspace.pk])


UNIFIED = {"platform": "instagram", "login_method": "unified"}


def test_unified_url_and_legacy_routes(launch, client, settings):
    _, url = launch
    html = client.get(url, secure=True).content.decode()
    assert 'name="login_method" value="unified"' in html
    assert "Continue with Instagram" in html
    assert 'value="instagram_login"' not in html
    direct = urlsplit(client.post(url, UNIFIED, secure=True).url)
    params = parse_qs(direct.query)
    assert direct.netloc == "www.facebook.com" and direct.path == "/dialog/oauth"
    assert params["config_id"] == ["703301"] and params["prompt"] == ["login"]
    assert params["client_id"] == ["5001"] and params["response_type"] == ["code"]
    assert params["redirect_uri"] == ["https://testserver/social-accounts/callback/instagram/"]
    assert params["state"] and "scope" not in params and "client_secret" not in params
    for platform in ("instagram", "facebook"):
        standard = parse_qs(urlsplit(client.post(url, {"platform": platform}, secure=True).url).query)
        assert "pages_show_list" in standard["scope"][0] and "config_id" not in standard
    settings.PLATFORM_INSTAGRAM_UNIFIED_CONFIG_ID = ""
    assert 'value="unified"' not in client.get(url, secure=True).content.decode()
    assert client.post(url, UNIFIED, secure=True).url == url


@pytest.fixture
def graph(monkeypatch):
    import httpx

    from providers.instagram import InstagramProvider

    calls = []

    def fetch(self, method, url, *, params=None, data=None, access_token=None, **kwargs):
        path = urlsplit(url).path.split("/", 2)[-1]
        calls.append((path, params or data or {}))
        if path == "oauth/access_token":
            assert "grant_type" not in (params or data)
            return httpx.Response(200, json={"access_token": "fixture-integration", "expires_in": 2000})
        assert access_token == "fixture-integration"
        if path == "me":
            assert params["fields"] == "client_business_id"
            return httpx.Response(200, json={"id": "999999", "client_business_id": "902344"})
        if path == "me/assigned_instagram_accounts":
            assert url.startswith("https://graph.facebook.com/v27.0/")
            if "after" in params:
                assert params["after"] == "cursor-fixture"
                return httpx.Response(200, json={"data": [{"id": "1202", "username": "two"}]})
            return httpx.Response(
                200,
                json={
                    "data": [{"id": "1201", "username": "one"}],
                    "paging": {"next": "https://other.invalid/", "cursors": {"after": "cursor-fixture"}},
                },
            )
        raise AssertionError(path)

    monkeypatch.setattr(InstagramProvider, "_request", fetch)
    monkeypatch.setattr("apps.social_accounts.views.subscribe_account_webhooks_task", lambda *args: None)
    return calls


def finish(client, url, bad_state=False):
    response = client.post(url, UNIFIED, secure=True)
    state = parse_qs(urlsplit(response.url).query)["state"][0]
    return client.get(
        reverse("social_accounts:oauth_callback", args=["instagram"]),
        {"code": "fixture-code", "state": "bad" if bad_state else state},
        secure=True,
    )


def test_only_assigned_accounts_are_selectable(launch, client, graph):
    from django.utils import timezone

    ws, url = launch
    r = finish(client, url)
    picker = reverse("social_accounts:select_account")
    assert r.url == picker
    assert [p[0] for p in graph] == [
        "oauth/access_token",
        "me",
        "me/assigned_instagram_accounts",
        "me/assigned_instagram_accounts",
    ]
    assert "fixture-integration" not in str(client.session.get("oauth_page_select"))
    page = client.get(picker, secure=True).content.decode()
    assert "one" in page and "two" in page and "fixture-integration" not in page
    assert not SocialAccount.objects.filter(workspace=ws).exists()
    client.post(picker, post_from_form(client, picker, "1202"), secure=True)
    account = SocialAccount.objects.get(workspace=ws)
    assert account.platform == "instagram" and account.account_platform_id == "1202"
    assert account.account_handle == "two" and account.instagram_business_id == "902344"
    assert account.oauth_access_token == "fixture-integration" and not account.oauth_facebook_user_access_token
    assert not account.webhook_target_id and not account.oauth_refresh_token
    assert 1800 < (account.token_expires_at - timezone.now()).total_seconds() <= 2000
    client.post(picker, {"selected_pages": ["1201"]}, secure=True)
    assert SocialAccount.objects.filter(workspace=ws).count() == 1
    reconnect = client.post(reverse("social_accounts:reconnect", args=[ws.id, account.id]), secure=True)
    assert parse_qs(urlsplit(reconnect.url).query)["config_id"] == ["703301"]


def test_reject_unassigned_and_invalid_state(launch, client, graph):
    ws, url = launch
    finish(client, url, bad_state=True)
    assert not graph
    finish(client, url)
    picker = reverse("social_accounts:select_account")
    assert client.post(picker, post_from_form(client, picker, "999999"), secure=True).status_code == 403
    assert not SocialAccount.objects.filter(workspace=ws).exists()


def test_chinese_connect_card(launch, client):
    _, url = launch
    client.cookies["ui_lang"] = "zh"
    html = client.get(url, secure=True).content.decode()
    assert "Instagram 直连" in html and "用 Instagram 继续" in html


def test_disabled_for_another_app_or_wrong_platform(launch, client, settings):
    _, url = launch
    assert client.post(url, {**UNIFIED, "platform": "facebook"}, secure=True).url == url
    settings.PLATFORM_INSTAGRAM_UNIFIED_CONFIG_ID = "invalid"
    assert client.post(url, UNIFIED, secure=True).url == url


def test_unified_delivery_and_permissions_use_ig_identity(launch, client, graph, monkeypatch):
    import httpx

    from apps.publisher.engine import _resolve_publish_credentials
    from apps.social_accounts.webhooks import record_missing_scopes, subscribe_account_webhooks
    from providers.instagram import InstagramProvider

    ws, url = launch
    finish(client, url)
    client.post(
        reverse("social_accounts:select_account"),
        {"selected_pages": ["1201"], "grant_nonce": client.session["oauth_page_select"]["grant_nonce"]},
        secure=True,
    )
    acc = SocialAccount.objects.get(workspace=ws)
    supported = {
        "instagram_basic",
        "instagram_manage_messages",
        "instagram_manage_insights",
        "instagram_content_publish",
        "instagram_manage_comments",
    }
    monkeypatch.setattr(InstagramProvider, "get_granted_scopes", lambda self, token: supported)
    assert not record_missing_scopes(acc)
    events = []

    def request(self, method, url, **kw):
        events.append((method, url, kw))
        return httpx.Response(200, json={"success": True, "data": []})

    monkeypatch.setattr(InstagramProvider, "_request", request)
    assert subscribe_account_webhooks(acc)
    assert len(events) == 1 and events[0][1].endswith("/1201/subscribed_apps")
    assert set(events[0][2]["params"]["subscribed_fields"].split(",")) == {"comments", "mentions", "messages"}
    creds = _resolve_publish_credentials(acc)
    assert creds["ig_user_id"] == "1201" and not creds.get("page_id")
    provider = InstagramProvider(creds)
    provider._fetch_direct_messages(acc.oauth_access_token)
    assert events[-1][1].endswith("/1201/conversations")


def test_config_change_and_cross_user_rejected(launch, client, settings, graph):
    _, url = launch
    resp = client.post(url, UNIFIED, secure=True)
    val = parse_qs(urlsplit(resp.url).query)["state"][0]
    settings.PLATFORM_INSTAGRAM_UNIFIED_CONFIG_ID = "1234"
    response = client.get(
        reverse("social_accounts:oauth_callback", args=["instagram"]), {"code": "code", "state": val}, secure=True
    )
    assert response.status_code == 403 and not graph
    finish(client, url)
    session = client.session
    session["oauth_page_select"]["user_id"] = "other"
    session.save()
    client.post(
        reverse("social_accounts:select_account"),
        {"selected_pages": ["1201"], "grant_nonce": client.session["oauth_page_select"]["grant_nonce"]},
        secure=True,
    )
    assert not SocialAccount.objects.filter(workspace=launch[0]).exists()


def test_expired_user_selection_and_missing_business(launch, client, graph):
    from unittest.mock import patch

    import httpx

    ws, url = launch
    finish(client, url)
    session = client.session
    session["oauth_page_select"]["valid_until"] = 1
    session.save()
    client.post(
        reverse("social_accounts:select_account"),
        {"selected_pages": ["1201"], "grant_nonce": client.session["oauth_page_select"]["grant_nonce"]},
        secure=True,
    )
    assert not SocialAccount.objects.filter(workspace=ws).exists()
    with patch(
        "providers.instagram.InstagramProvider._request",
        side_effect=[httpx.Response(200, json={"access_token": "opaque"}), httpx.Response(200, json={"id": "998"})],
    ):
        finish(client, url)
    assert "oauth_page_select" not in client.session


def test_legacy_to_unified_drops_page_secrets(launch, client, graph):
    ws, url = launch
    acc = SocialAccount.objects.create(
        workspace=ws,
        platform="instagram",
        account_platform_id="1201",
        account_name="Old",
        webhook_target_id="300",
        oauth_facebook_user_access_token="stale",
        oauth_refresh_token="old",
    )
    finish(client, url)
    client.post(
        reverse("social_accounts:select_account"),
        {"selected_pages": ["1201"], "grant_nonce": client.session["oauth_page_select"]["grant_nonce"]},
        secure=True,
    )
    acc.refresh_from_db()
    assert (
        acc.instagram_business_id == "902344"
        and not acc.webhook_target_id
        and not acc.oauth_facebook_user_access_token
        and not acc.oauth_refresh_token
    )
    assert SocialAccount.objects.filter(workspace=ws).count() == 1


def post_from_form(client, picker, page_id):
    import re

    markup = client.get(picker, secure=True).content.decode()
    nonce = re.search(r'name="grant_nonce" value="([a-zA-Z0-9_-]+)"', markup)
    return {"selected_pages": [page_id], "grant_nonce": nonce.group(1) if nonce else ""}


def test_previous_tab_cannot_accept_a_newer_grant(launch, client, graph, organization, user):
    first, url = launch
    second = Workspace.objects.create(organization=organization, name="different")
    WorkspaceMembership.objects.create(user=user, workspace=second, workspace_role="manager")
    picker = reverse("social_accounts:select_account")
    assert finish(client, url).url == picker
    previous = post_from_form(client, picker, "1202")
    assert finish(client, reverse("social_accounts:connect", args=[second.pk])).url == picker
    current = post_from_form(client, picker, "1202")
    assert client.post(picker, previous, secure=True).status_code == 403
    assert not SocialAccount.objects.filter(workspace__in=[first, second]).exists()
    assert current["grant_nonce"] and current["grant_nonce"] != previous["grant_nonce"]
    assert client.post(picker, {"selected_pages": ["1202"]}, secure=True).status_code == 403
    assert not SocialAccount.objects.filter(workspace__in=[first, second]).exists()
    client.post(picker, current, secure=True)
    assert SocialAccount.objects.filter(workspace=second, account_platform_id="1202").count() == 1
    assert not SocialAccount.objects.filter(workspace=first).exists()


def test_unified_reply_service_keeps_message_restrictions(launch, monkeypatch):
    from datetime import timedelta

    import httpx
    from django.utils import timezone

    from apps.inbox.models import InboxMessage
    from apps.inbox.services import send_reply
    from providers.exceptions import MessagingError
    from providers.instagram import InstagramProvider

    ws, _ = launch
    acc = SocialAccount.objects.create(
        workspace=ws,
        account_platform_id="1201",
        account_name="one",
        platform="instagram",
        instagram_business_id="902344",
        oauth_access_token="stub",
        connection_status="connected",
    )
    msg = InboxMessage.objects.create(
        workspace=ws,
        social_account=acc,
        message_type="dm",
        sender_name="Client",
        sender_handle="9087",
        body="Hello",
        platform_message_id="inbound",
        received_at=timezone.now() - timedelta(minutes=5),
        extra={"sender_id": "9087", "conversation_id": "chat"},
    )
    calls = []

    def outgoing(self, method, url, **kw):
        calls.append((method, url, kw.get("json")))
        return httpx.Response(200, json={"message_id": "sent-record"})

    monkeypatch.setattr(InstagramProvider, "_request", outgoing)
    reply = send_reply(message=msg, body="Thanks")
    assert reply.platform_reply_id == "sent-record"
    assert len(calls) == 1 and calls[0][0] == "POST" and calls[0][1].endswith("/1201/messages")
    assert calls[0][2]["recipient"]["id"] == "9087"
    for field, bad in [
        ("instagram_business_id", None),
        ("messaging_access", False),
        ("missing_scopes", ["instagram_manage_messages"]),
    ]:
        old = getattr(acc, field)
        setattr(acc, field, bad)
        acc.save(update_fields=[field])
        with pytest.raises(MessagingError):
            send_reply(message=msg, body="Blocked")
        setattr(acc, field, old)
        acc.save(update_fields=[field])
    msg.received_at = timezone.now() - timedelta(days=2)
    msg.save(update_fields=["received_at"])
    with pytest.raises(MessagingError):
        send_reply(message=msg, body="Expired")
    assert len(calls) == 1


@pytest.mark.parametrize("enabled", [True, False])
def test_unified_login_form_action_redirect_chain(enabled, monkeypatch):
    """Meta redirects the form through its business domain after the first OAuth hop."""
    import os
    import subprocess
    import sys

    monkeypatch.setenv("PLATFORM_INSTAGRAM_UNIFIED_CONFIG_ID", "703301" if enabled else "")
    code = "from config.settings.base import CSP_FORM_ACTION; print(' '.join(CSP_FORM_ACTION))"
    origins = subprocess.check_output([sys.executable, "-c", code], env=os.environ.copy(), text=True).split()
    assert "https://www.facebook.com" in origins
    assert ("https://business.facebook.com" in origins) is enabled
    assert "https:" not in origins and "*" not in origins and "https://*.facebook.com" not in origins
