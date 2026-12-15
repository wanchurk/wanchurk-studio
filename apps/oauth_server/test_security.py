"""Exercise the MCP issuer with synthetic credentials and no outbound requests."""

import base64
import hashlib
import json
import secrets
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from django.test import Client
from oauth2_provider.models import get_access_token_model, get_application_model, get_refresh_token_model
from oauth2_provider.settings import oauth2_settings

from apps.mcp.tests.test_oauth_auth import _make_user_with_workspace, _mint_oauth_token
from apps.members.models import WorkspaceMembership

CALLBACK = "https://client.example.com/return"


@pytest.mark.parametrize(
    "gate",
    [
        "IMPLICIT_GRANT",
        "PASSWORD_GRANT",
        "PKCE_METHOD",
        "ACCESS_TOKEN_TRANSPORT",
        "AUTHZ_RESPONSE_ISS",
        "TOKEN_STORAGE",
        "REFRESH_TOKEN",
    ],
)
def test_oauth_security_gates(gate):
    assert getattr(oauth2_settings, f"COMPLIANT_BCP_RFC9700_{gate}") is True
    if gate == "REFRESH_TOKEN":
        assert oauth2_settings.ROTATE_REFRESH_TOKEN is True
        assert oauth2_settings.REFRESH_TOKEN_REUSE_PROTECTION is True
        assert oauth2_settings.REFRESH_TOKEN_GRACE_PERIOD_SECONDS == 0


def _ping(token, query=None):
    path = "/api/v1/mcp/"
    headers = {}
    if query:
        path += "?" + urlencode({query: token})
    else:
        headers["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    return (
        Client()
        .post(
            path,
            data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}),
            content_type="application/json",
            secure=True,
            **headers,
        )
        .status_code
    )


@pytest.mark.django_db
@pytest.mark.parametrize("query", ["api_key", "access_token"])
def test_oauth_bearers_require_a_header(query):
    user, _, _ = _make_user_with_workspace("transport@example.com", WorkspaceMembership.WorkspaceRole.OWNER)
    token = _mint_oauth_token(user)
    assert _ping(token) == 200
    assert _ping(token, query) == 401


def _exchange(client, fields):
    return client.post(
        "/oauth/token/", data=urlencode(fields), content_type="application/x-www-form-urlencoded", secure=True
    )


@pytest.mark.django_db
def test_public_mcp_authorization_code_and_rotation():
    user, _, _ = _make_user_with_workspace("issuer@example.com", WorkspaceMembership.WorkspaceRole.OWNER)
    app_model = get_application_model()
    app = app_model.objects.create(
        client_type=app_model.CLIENT_PUBLIC,
        authorization_grant_type=app_model.GRANT_AUTHORIZATION_CODE,
        redirect_uris=CALLBACK,
        skip_authorization=True,
    )
    client = Client()
    client.force_login(user)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    arguments = {
        "client_id": app.client_id,
        "response_type": "code",
        "redirect_uri": CALLBACK,
        "state": "preserved",
        "scope": "mcp",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    response = client.get("/oauth/authorize/", arguments, secure=True)
    assert response.status_code == 302
    location = urlsplit(response["Location"])
    assert location._replace(query="").geturl() == CALLBACK
    params = parse_qs(location.query)
    assert params["state"] == ["preserved"]
    discovery = client.get("/.well-known/oauth-authorization-server", secure=True).json()
    assert params.get("iss") == [discovery["issuer"]]
    assert discovery["authorization_response_iss_parameter_supported"] is True
    fields = {"grant_type": "authorization_code", "client_id": app.client_id, "redirect_uri": CALLBACK}
    first = _exchange(client, {**fields, "code": params["code"][0], "code_verifier": verifier})
    assert first.status_code == 200
    initial = first.json()
    assert _ping(initial["access_token"]) == 200
    access = get_access_token_model()
    refresh = get_refresh_token_model()
    for model, field in [(access, "access_token"), (refresh, "refresh_token")]:
        digest = hashlib.sha256(initial[field].encode()).hexdigest()
        assert model.objects.filter(token_checksum=digest, token="").exists()
    rotation = {"grant_type": "refresh_token", "client_id": app.client_id, "refresh_token": initial["refresh_token"]}
    rotated = _exchange(client, rotation)
    assert rotated.status_code == 200
    replacement = rotated.json()
    assert replacement["refresh_token"] != initial["refresh_token"]
    assert _ping(replacement["access_token"]) == 200
    assert not access.objects.exclude(token="").exists()
    assert not refresh.objects.exclude(token="").exists()
    assert _exchange(client, rotation).status_code == 400
    assert _ping(replacement["access_token"]) == 401
    assert not refresh.objects.filter(revoked__isnull=True).exists()
