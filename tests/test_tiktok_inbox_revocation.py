"""TikTok revoke: real provider and HTTP serialization, never a remote request."""

import secrets
from urllib.parse import parse_qs

import httpx
import pytest
from django.core.exceptions import PermissionDenied
from django.db import DatabaseError, connection, transaction
from django.urls import reverse

from apps.analytics import tiktok_access
from apps.composer.models import PlatformPost, Post
from apps.social_accounts.models import SocialAccount
from apps.tiktok_inbox import consent, queue
from apps.tiktok_inbox.models import Transfer, UploadFence, UploadGrant
from providers.tiktok import TikTokProvider
from tests import test_tiktok_inbox as base

studio = base.studio
material = base.material
wire = base.wire

# Shipped account-stats contract: test_explicit_revoke_invalidates_local_grant_before_next_sync.
CASES = {
    "confirmed": (200, b"{}"),
    "space": (200, b" { }\n"),
    "moved": (301, b"{}"),
    "redirect": (302, b"{}"),
    "temporary": (307, b"{}"),
    "permanent": (308, b"{}"),
    "denied": (200, b'{"error":"invalid_request"}'),
    "nested": (200, b'{"error":{"code":"access_denied"}}'),
    "foreign": (200, b'{"error":{"code":"ok"}}'),
    "unknown": (200, b'{"success": true}'),
    "wrong-type": (200, b"{}"),
    "absent": (200, b""),
    "empty-list": (200, b"[]"),
    "null": (200, b"null"),
    "bad": (200, b"{"),
    "no-content": (204, b""),
    "accepted": (202, b"{}"),
    "refused": (403, b"{}"),
    "unavailable": (503, b"{}"),
    "timeout": (0, b""),
}


def _transport(monkeypatch, name, bearer, hook=None):
    observed = []

    def send(client, request, **kwargs):
        data = parse_qs(request.content.decode())
        observed.append(
            request.method == "POST"
            and request.url.path == "/v2/oauth/revoke/"
            and data.get("client_key") == ["local-demo"]
            and data.get("token") == [bearer]
        )
        if hook:
            hook()
        status, body = CASES[name]
        if not status:
            raise httpx.ReadTimeout("offline", request=request)
        headers = {"Content-Type": "text/plain" if name == "wrong-type" else "application/json; charset=utf-8"}
        if 300 <= status < 400:
            headers["Location"] = "https://redirect.invalid/"
        return httpx.Response(status, content=body, headers=headers, request=request)

    monkeypatch.setattr(httpx.Client, "send", send)
    return observed


@pytest.mark.django_db
@pytest.mark.parametrize("name", CASES)
def test_revoke_needs_explicit_evidence(name, monkeypatch):
    bearer = secrets.token_urlsafe(24)
    seen = _transport(monkeypatch, name, bearer)
    cleanup = []
    monkeypatch.setattr(
        tiktok_access, "forget_stats_grant", lambda app, token: cleanup.append(app == "local-demo" and token == bearer)
    )
    result = TikTokProvider({"client_key": "local-demo"}).revoke_token(bearer)
    expected = name in ("confirmed", "space")
    assert seen == [True]
    assert result is expected
    assert cleanup == ([True] if expected else [])


def _stats_error(monkeypatch, mode):
    seen = []

    def fail(*args):
        seen.append(True)
        if mode == "sql":
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1 / 0")
        raise RuntimeError("local metrics unavailable")

    monkeypatch.setattr(tiktok_access, "forget_stats_grant", fail)
    return seen


@pytest.mark.django_db
@pytest.mark.parametrize("mode", ["runtime", "sql"])
def test_confirmed_revoke_survives_stats_failure(mode, monkeypatch):
    bearer = secrets.token_urlsafe(24)
    requests = _transport(monkeypatch, "confirmed", bearer)
    stats = _stats_error(monkeypatch, mode)
    response = TikTokProvider({"client_key": "local-demo"}).revoke_token(bearer)
    assert requests == stats == [True]
    assert response is True
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")
        assert cursor.fetchone() == (1,)


def _pair(s):
    shared = base.connect(s)
    other = base._sibling_space(s)
    departing = base.connect(other, bearer=shared.oauth_access_token)
    url = reverse("social_accounts:disconnect", args=[other.ws.pk, departing.pk])
    return shared, departing, url


def _denied(s, account, stale, ticket):
    with pytest.raises(PermissionDenied):
        consent.check(account)
    with pytest.raises(PermissionDenied), transaction.atomic():
        consent.record(account, stale)
    assert base.send(s, account, ticket).status_code == 403


@pytest.mark.parametrize("point", ["before-init", "before-put"])
@pytest.mark.parametrize(
    "name", ["confirmed", "sql", "redirect", "temporary", "permanent", "denied", "unknown", "absent", "timeout"]
)
def test_peer_receipts(studio, wire, material, monkeypatch, name, point):
    s = studio
    shared, departing, url = _pair(s)
    neighbor = base.connect(s, remote="neighbor")
    unchanged = UploadGrant.objects.values().get(account=neighbor)
    old = base._local_observation(s, shared)
    grant = UploadGrant.objects.get(account=shared)
    previous = UploadGrant.objects.values().get(account=shared)
    fence = UploadFence.objects.get(pk=grant.credential)
    ticket = base.prepare(s, shared, material)
    assert base.send(s, shared, ticket).status_code == 202
    job = Transfer.objects.get(account_id=shared.pk)
    draft = Post.objects.create(workspace=s.ws, author=s.user, caption="Local draft")
    req = _transport(monkeypatch, "confirmed" if name == "sql" else name, shared.oauth_access_token)
    stats = _stats_error(monkeypatch, "sql") if name == "sql" else []
    responses = []

    def disconnect():
        responses.append(s.client.post(url, secure=True).status_code)

    if point == "before-put":
        wire.hook = lambda stage: disconnect() if stage == "init" else None
    else:
        disconnect()
    queue.process(job.pk)
    queue.process(job.pk)
    job.refresh_from_db()
    assert req == [True] and responses == [302]
    assert stats == ([True] if name == "sql" else [])
    assert not SocialAccount.objects.filter(pk=departing.pk).exists()
    assert UploadGrant.objects.values().get(account=neighbor) == unchanged
    assert Post.objects.get(pk=draft.pk).caption == "Local draft" and not PlatformPost.objects.exists()
    if name in ("confirmed", "sql"):
        assert job.state == "blocked" and wire.calls == ([] if point == "before-init" else ["init"])
        assert not job.put_at
        if point == "before-put":
            assert job.publish_id
        after = UploadGrant.objects.get(account=shared)
        assert not after.receipt and not after.credential and after.expires_at is None
        assert after.generation != grant.generation and UploadFence.objects.get(pk=fence.pk).revision != fence.revision
        _denied(s, shared, old, ticket)
    else:
        assert job.state == "processing" and wire.calls == ["init", "put"]
        assert UploadGrant.objects.values().get(account=shared) == previous
        assert UploadFence.objects.get(pk=fence.pk).revision == fence.revision
        assert consent.check(shared)[1] == grant.generation


@pytest.mark.parametrize("point", ["before-init", "before-put"])
@pytest.mark.django_db(transaction=True)
def test_confirmed_local_write_failure_recovers_without_resend(studio, material, wire, monkeypatch, point):
    s = studio
    a, b, url = _pair(s)
    stale = base._local_observation(s, a)
    key = UploadGrant.objects.get(account=a).credential
    revision = UploadFence.objects.get(pk=key).revision
    ticket = base.prepare(s, a, material)
    assert base.send(s, a, ticket).status_code == 202
    job = Transfer.objects.get(account_id=a.pk)
    seen = _transport(monkeypatch, "confirmed", a.oauth_access_token)
    failed = []

    def fail(grants):
        failed.append(True)
        raise DatabaseError("synthetic receipt write failure")

    results = []

    def disconnect():
        with monkeypatch.context() as m:
            m.setattr(consent, "_clear", fail)
            results.append(s.client.post(url, secure=True).status_code)

    if point == "before-put":
        wire.hook = lambda stage: disconnect() if stage == "init" else None
    else:
        disconnect()
    queue.process(job.pk)
    assert failed == [True] and results == [503] and seen == [True]
    assert SocialAccount.objects.filter(pk=b.pk).exists()
    assert UploadFence.objects.get(pk=key).revision == revision
    assert UploadGrant.objects.get(account=a).receipt
    _denied(s, a, stale, ticket)
    job.refresh_from_db()
    assert job.state == "blocked" and not job.put_at
    assert s.client.post(url, secure=True).status_code == 302
    assert seen == [True] and not SocialAccount.objects.filter(pk=b.pk).exists()
    assert not UploadGrant.objects.get(account=a).receipt
    assert UploadFence.objects.get(pk=key).revision != revision
    _denied(s, a, stale, ticket)
    queue.process(job.pk)
    assert wire.calls == ([] if point == "before-init" else ["init"])


@pytest.mark.django_db(transaction=True)
def test_reentrant_disconnect_is_not_a_second_remote_attempt(studio, monkeypatch):
    s = studio
    a, b, url = _pair(s)
    calls = []

    def inside():
        if not calls:
            calls.append(0)
            calls[0] = s.client.post(url, secure=True).status_code

    seen = _transport(monkeypatch, "confirmed", a.oauth_access_token, inside)
    assert s.client.post(url, secure=True).status_code == 302
    assert calls == [409] and seen == [True]
    assert not UploadGrant.objects.get(account=a).receipt
    assert not SocialAccount.objects.filter(pk=b.pk).exists()


@pytest.mark.parametrize("change", ["rotation", "app", "org", "disabled"])
def test_binding_uses_actual_revocation(studio, monkeypatch, settings, change):
    from apps.organizations.models import Organization
    from apps.workspaces.models import Workspace
    from providers.types import OAuthTokens

    s = studio
    a, b, url = _pair(s)
    old = a.oauth_access_token
    key = UploadGrant.objects.get(account=a).credential
    revision = UploadFence.objects.get(pk=key).revision
    other = base._sibling_space(s)
    if change == "org":
        other.org = Organization.objects.create(name="Unrelated tenant")
        other.ws = Workspace.objects.create(organization=other.org, name="Other")
        settings.STUDIO_TIKTOK_INBOX_ORGANIZATION_ID = str(other.org.pk)
    c = base.connect(other, bearer=old if change in ("org", "app") else None)
    if change == "app":
        tokens = OAuthTokens(
            access_token=old, expires_in=7200, scope="video.upload", raw_response={"open_id": c.account_platform_id}
        )
        cp = consent.fence_exchange(other.ws.pk, s.org.pk, "elsewhere", tokens)
        with transaction.atomic():
            consent.record(c, ("elsewhere", tokens, cp))
    settings.STUDIO_TIKTOK_INBOX_ORGANIZATION_ID = str(s.org.pk)
    preserved = UploadGrant.objects.values().get(account=c)
    assert preserved["credential"] and preserved["credential"] != key
    new = []

    def during():
        if change == "rotation":
            current = base.connect(s)
            new.append(UploadGrant.objects.values().get(account=current))
        if change == "disabled":
            settings.STUDIO_TIKTOK_INBOX_ENABLED = False
        settings.PLATFORM_CREDENTIALS_FROM_ENV = {
            "tiktok": {**settings.PLATFORM_CREDENTIALS_FROM_ENV["tiktok"], "client_key": "elsewhere"}
        }

    seen = _transport(monkeypatch, "confirmed", old, during)
    assert s.client.post(url, secure=True).status_code == 302
    assert seen == [True] and not SocialAccount.objects.filter(pk=b.pk).exists()
    assert UploadFence.objects.get(pk=key).revision != revision
    assert UploadGrant.objects.values().get(account=c) == preserved
    if change == "rotation":
        assert len(new) == 1 and new[0]["credential"] != key and UploadGrant.objects.values().get(account=a) == new[0]
    else:
        assert not UploadGrant.objects.get(account=a).receipt
