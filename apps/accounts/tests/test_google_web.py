"""Website Google login; only Google's HTTP boundary is replaced in these tests."""

import base64
import copy
import hashlib
import re
import secrets
from urllib.parse import parse_qs, urlsplit

import pytest
from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialAccount, SocialApp, SocialToken
from allauth.socialaccount.providers.google.views import GoogleOAuth2Adapter
from allauth.socialaccount.providers.oauth2.client import OAuth2Client
from django.contrib.sites.models import Site
from django.core import mail
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import OAuthConnection, User

pytestmark = pytest.mark.django_db
HOST = "studio.example.com"
BASE = "https://" + HOST
EMAIL = "member@example.com"
CLIENT = "website-client"


@pytest.fixture
def web(settings):
    providers = copy.deepcopy(settings.SOCIALACCOUNT_PROVIDERS)
    providers["google"]["APP"] = {"client_id": CLIENT, "secret": secrets.token_urlsafe()}
    settings.SOCIALACCOUNT_PROVIDERS = providers
    return Client(enforce_csrf_checks=True, HTTP_HOST=HOST, REMOTE_ADDR="192.0.2.93")


def post(web, url, **fields):
    return web.post(
        url, {**fields, "csrfmiddlewaretoken": web.cookies["csrftoken"].value}, secure=True, HTTP_ORIGIN=BASE
    )


def begin(web, *, connect=False):
    page = web.get(reverse("accounts:settings" if connect else "account_login"), secure=True)
    assert page.status_code == 200
    route = reverse("google_login")
    if connect:
        route += "?process=connect"
    result = post(web, route)
    assert result.status_code == 302
    link = urlsplit(result.url)
    assert link.hostname == "accounts.google.com"
    params = parse_qs(link.query)
    assert params["client_id"] == [CLIENT]
    assert params["redirect_uri"] == [BASE + reverse("google_callback")]
    assert params["state"][0]
    return params


def finish(web, monkeypatch, params, *, uid="google-one", email=EMAIL, verified=True, hosted=True):
    info = {"id": uid, "email": email, "verified_email": verified, "given_name": "Jo"}
    if hosted:
        info["hd"] = "example.com"
    called = []

    def exchange(client, code, pkce_code_verifier=None, **kwargs):
        assert client.consumer_key == CLIENT and client.callback_url == params["redirect_uri"][0]
        if "code_challenge" in params:
            assert pkce_code_verifier
            digest = hashlib.sha256(pkce_code_verifier.encode("ascii")).digest()
            assert base64.urlsafe_b64encode(digest).rstrip(b"=").decode() == params["code_challenge"][0]
        called.append(True)
        return {"access_token": secrets.token_urlsafe()}

    monkeypatch.setattr(OAuth2Client, "get_access_token", exchange)
    monkeypatch.setattr(GoogleOAuth2Adapter, "_fetch_user_info", lambda self, token: info)
    response = web.get(
        reverse("google_callback"), {"code": secrets.token_urlsafe(), "state": params["state"][0]}, secure=True
    )
    assert called == [True]
    return response


def existing(web, *, login=False, verified=False):
    password = secrets.token_urlsafe()
    user = User.objects.create_user(email=EMAIL, password=password, tos_accepted_at=timezone.now())
    EmailAddress.objects.create(user=user, email=EMAIL, primary=True, verified=verified)
    if login:
        web.get(reverse("account_login"), secure=True)
        assert post(web, reverse("account_login"), login=EMAIL, password=password).status_code == 302
        assert web.session["_auth_user_id"] == str(user.pk)
    return user, password


@pytest.mark.parametrize("missing", ["client_id", "secret"])
def test_no_broken_login_when_incomplete(web, settings, missing):
    settings.SOCIALACCOUNT_PROVIDERS["google"]["APP"][missing] = " "
    for view in ("account_login", "account_signup"):
        body = web.get(reverse(view), secure=True).content
        assert b'type="password"' in body
        assert reverse("google_login").encode() not in body
    assert post(web, reverse("google_login")).status_code == 404
    assert web.get(reverse("google_callback"), secure=True).status_code == 404


def test_csrf_and_identity_scopes(web):
    assert web.post(reverse("google_login"), secure=True).status_code == 403
    data = begin(web)
    assert set(data["scope"][0].split()) == {"openid", "profile", "email"}
    assert data["code_challenge_method"] == ["S256"]
    assert data["access_type"] == ["online"]
    assert "client_secret" not in data


@pytest.mark.parametrize("verified", [True, False])
def test_email_collision_never_links_or_changes_password(web, monkeypatch, verified):
    user, password = existing(web, verified=verified)
    before = user.password
    result = finish(web, monkeypatch, begin(web), email=EMAIL.upper())
    user.refresh_from_db()
    assert user.password == before and user.check_password(password)
    assert result.status_code == 302 and result.url == reverse("account_login")
    assert "_auth_user_id" not in web.session
    assert User.objects.count() == 1 and not OAuthConnection.objects.exists() and not SocialAccount.objects.exists()
    assert b"sign in with your password" in web.get(result.url, secure=True).content.lower()


@pytest.mark.parametrize("email,verified,hosted", [(EMAIL, False, True), ("", True, True), (EMAIL, True, False)])
def test_insufficient_proof_does_not_auto_register(web, monkeypatch, email, verified, hosted):
    result = finish(web, monkeypatch, begin(web), email=email, verified=verified, hosted=hosted)
    assert result.status_code == 302 and result.url == reverse("account_login")
    assert "_auth_user_id" not in web.session and not User.objects.exists() and not SocialAccount.objects.exists()


def test_new_google_user_then_return_by_subject(web, monkeypatch):
    result = finish(web, monkeypatch, begin(web))
    user = User.objects.get()
    assert result.status_code == 302 and web.session["_auth_user_id"] == str(user.pk)
    assert user.tos_accepted_at is None and web.get("/", secure=True).url == reverse("accounts:accept_terms")
    assert EmailAddress.objects.get(user=user, primary=True).verified
    assert SocialAccount.objects.get().user_id == OAuthConnection.objects.get().user_id == user.pk
    second = Client(enforce_csrf_checks=True, HTTP_HOST=HOST)
    finish(second, monkeypatch, begin(second), email="changed@example.com")
    assert second.session["_auth_user_id"] == str(user.pk) and User.objects.count() == 1
    assert not SocialToken.objects.exists()


def test_link_needs_verified_primary_and_password_login(web):
    user, _ = existing(web, login=True)
    url = reverse("accounts:settings")
    web.cookies["ui_lang"] = "zh"
    assert "验证邮箱" in web.get(url, secure=True).content.decode()
    assert post(web, reverse("google_login") + "?process=connect").url == url
    EmailAddress.objects.filter(user=user).update(verified=True)
    other = Client(HTTP_HOST=HOST)
    other.force_login(user)
    assert other.post(reverse("google_login") + "?process=connect", secure=True).url == url
    assert not SocialAccount.objects.exists()


@pytest.mark.parametrize("changed", ["local", "google", "provider_verified"])
def test_link_rechecks_both_sides(web, monkeypatch, changed):
    user, password = existing(web, login=True, verified=True)
    auth = begin(web, connect=True)
    if changed == "local":
        EmailAddress.objects.filter(user=user).update(verified=False)
    result = finish(
        web,
        monkeypatch,
        auth,
        email="different@example.com" if changed == "google" else EMAIL,
        verified=changed != "provider_verified",
    )
    user.refresh_from_db()
    assert result.url == reverse("accounts:settings") and user.check_password(password)
    assert web.session["_auth_user_id"] == str(user.pk)
    assert not SocialAccount.objects.exists() and not OAuthConnection.objects.exists()


def test_explicit_link_preserves_original_login_and_workspace(web, monkeypatch):
    user, password = existing(web, login=True, verified=True)
    workspace = user.last_workspace_id
    before = user.password
    body = web.get(reverse("accounts:settings"), secure=True).content
    assert b"?process=connect" in body and b"Link Google" in body
    result = finish(web, monkeypatch, begin(web, connect=True))
    assert result.url == reverse("accounts:settings")
    user.refresh_from_db()
    assert user.password == before and user.check_password(password) and user.last_workspace_id == workspace
    assert SocialAccount.objects.get().user_id == OAuthConnection.objects.get().user_id == user.pk
    assert b"?process=connect" not in web.get(result.url, secure=True).content
    other = Client(enforce_csrf_checks=True, HTTP_HOST=HOST)
    finish(other, monkeypatch, begin(other))
    assert other.session["_auth_user_id"] == str(user.pk) and User.objects.count() == 1


def test_cancel_shows_local_message(web):
    state = begin(web)["state"][0]
    web.cookies["ui_lang"] = "zh"
    res = web.get(reverse("google_callback"), {"state": state, "error": "access_denied"}, secure=True)
    assert res.status_code == 302 and res.url == reverse("account_login")
    assert "已取消" in web.get(res.url, secure=True).content.decode()
    assert not User.objects.exists()


def test_verify_email_then_link_for_legacy_member(web, monkeypatch):
    user, password = existing(web, login=True)
    # Legacy accounts may not yet have an allauth EmailAddress.
    EmailAddress.objects.filter(user=user).delete()
    url = reverse("account_email")
    response = web.get(url, secure=True)
    assert response.status_code == 200 and b"action_send" in response.content
    assert post(web, url, email=EMAIL, action_send="1").status_code == 302
    assert len(mail.outbox) == 1 and mail.outbox[0].to == [EMAIL]
    path = re.search(r"/accounts/confirm-email/[^\s]+/", mail.outbox[0].body).group(0)
    confirmation = web.get(path, secure=True)
    assert confirmation.status_code == 200 and b"csrfmiddlewaretoken" in confirmation.content
    assert post(web, path).status_code == 302
    assert EmailAddress.objects.get(user=user, email=EMAIL, primary=True).verified
    assert not SocialAccount.objects.exists()
    assert finish(web, monkeypatch, begin(web, connect=True)).url == reverse("accounts:settings")
    assert SocialAccount.objects.get().user_id == user.pk
    returning = Client(enforce_csrf_checks=True, HTTP_HOST=HOST, REMOTE_ADDR="192.0.2.97")
    returning.get(reverse("account_login"), secure=True)
    assert post(returning, reverse("account_login"), login=EMAIL, password=password).status_code == 302
    assert returning.session["_auth_user_id"] == str(user.pk)


def test_new_gmail_member(web, monkeypatch):
    result = finish(web, monkeypatch, begin(web), email="new-member@gmail.com", hosted=False)
    assert result.status_code == 302 and web.session["_auth_user_id"] == str(User.objects.get().pk)
    assert User.objects.get().tos_accepted_at is None


def test_login_entry_does_not_expand_scope_and_keeps_local_next(web, monkeypatch):
    email = "someone@gmail.com"
    user = User.objects.create_user(email=email, tos_accepted_at=timezone.now())
    SocialAccount.objects.create(user=user, provider="google", uid="google-one")
    web.get(reverse("account_login"), secure=True)
    target = reverse("accounts:settings")
    res = post(web, reverse("google_login") + "?scope=additional&next=" + target)
    params = parse_qs(urlsplit(res.url).query)
    assert set(params["scope"][0].split()) == {"openid", "email", "profile"}
    assert finish(web, monkeypatch, params, email=email, hosted=False).url == target


def test_existing_subject_cannot_be_reassigned(web, monkeypatch):
    other = User.objects.create_user(email="first@example.com")
    SocialAccount.objects.create(user=other, provider="google", uid="google-one", extra_data={"first": True})
    before = SocialAccount.objects.values().get()
    user, password = existing(web, login=True, verified=True)
    res = finish(web, monkeypatch, begin(web, connect=True))
    assert res.url == reverse("accounts:settings") and web.session["_auth_user_id"] == str(user.pk)
    user.refresh_from_db()
    assert user.check_password(password) and SocialAccount.objects.get().user_id == other.pk
    assert not OAuthConnection.objects.filter(user=user).exists()
    assert SocialAccount.objects.values().get() == before


@pytest.mark.parametrize("configured", [True, False])
def test_database_app_cannot_replace_website_client(web, settings, configured):
    saved = SocialApp.objects.create(
        provider="google", name="other app", client_id="database-only", secret=secrets.token_urlsafe()
    )
    saved.sites.add(Site.objects.get_current())
    if not configured:
        settings.SOCIALACCOUNT_PROVIDERS["google"]["APP"] = {"client_id": "", "secret": ""}
    page = web.get(reverse("account_login"), secure=True)
    assert page.status_code == 200
    assert page.content.count(reverse("google_login").encode()) == int(configured)
    if configured:
        assert begin(web)["client_id"] == [CLIENT]
    else:
        assert post(web, reverse("google_login")).status_code == 404
        assert web.get(reverse("google_callback"), secure=True).status_code == 404
