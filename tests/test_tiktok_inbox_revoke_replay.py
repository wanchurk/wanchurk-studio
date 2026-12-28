"""Replay boundaries and stale disconnects for the TikTok inbox."""

import pytest
from django.core.exceptions import PermissionDenied
from django.db import DatabaseError

from apps.social_accounts.models import SocialAccount
from apps.tiktok_inbox import consent
from apps.tiktok_inbox.models import UploadFence, UploadGrant
from tests import test_tiktok_inbox as base
from tests.test_tiktok_inbox_revocation import _pair, _transport

studio = base.studio
wire = base.wire
material = base.material
pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("name", ["timeout", "redirect", "denied", "absent"])
def test_unconfirmed_local_delete_retry_is_local_only(studio, monkeypatch, name):
    s = studio
    a, b, url = _pair(s)
    old = UploadGrant.objects.values().get(account=a)
    fence = UploadFence.objects.get(pk=old["credential"])
    seen = _transport(monkeypatch, name, a.oauth_access_token)

    def fail(*args, **kwargs):
        raise DatabaseError("local delete unavailable")

    with monkeypatch.context() as m:
        m.setattr(SocialAccount, "delete", fail)
        with pytest.raises(DatabaseError):
            s.client.post(url, secure=True)
    assert seen == [True] and SocialAccount.objects.filter(pk=b.pk).exists()
    assert consent.check(a)
    assert s.client.post(url, secure=True).status_code == 302
    assert seen == [True]
    assert not SocialAccount.objects.filter(pk=b.pk).exists()
    assert UploadGrant.objects.values().get(account=a) == old
    assert UploadFence.objects.get(pk=fence.pk).revision == fence.revision
    assert consent.check(a)


@pytest.mark.parametrize("name", ["confirmed", "timeout"])
def test_departing_rotation_while_revoke_in_flight(studio, monkeypatch, name):
    from types import SimpleNamespace

    s = studio
    a, b, url = _pair(s)
    original = UploadGrant.objects.values().get(account=a)
    changed = []

    def rotate():
        newer = base.connect(SimpleNamespace(ws=b.workspace))
        changed.append(UploadGrant.objects.values().get(account=newer))

    calls = _transport(monkeypatch, name, a.oauth_access_token, rotate)
    resp = s.client.post(url, secure=True)
    assert calls == [True] and len(changed) == 1 and changed[0]["account_id"] == b.pk
    assert changed[0]["credential"] != original["credential"]
    assert resp.status_code == 409
    b.refresh_from_db()
    assert consent.check(b) and UploadGrant.objects.values().get(account=b) == changed[0]
    if name == "confirmed":
        with pytest.raises(PermissionDenied):
            consent.check(a)
    else:
        assert UploadGrant.objects.values().get(account=a) == original and consent.check(a)


def test_absent_provider_response_never_confirms(studio, monkeypatch):
    from providers.tiktok import TikTokProvider

    a, b, url = _pair(studio)
    prior = UploadGrant.objects.values().get(account=a)
    revision = UploadFence.objects.get(pk=prior["credential"]).revision
    seen = []

    def missing(self, method, url, *, data):
        seen.append(method == "POST" and url.endswith("/oauth/revoke/") and data["token"] == a.oauth_access_token)
        return None

    monkeypatch.setattr(TikTokProvider, "_request", missing)
    assert studio.client.post(url, secure=True).status_code == 302
    assert seen == [True] and not SocialAccount.objects.filter(pk=b.pk).exists()
    assert UploadGrant.objects.values().get(account=a) == prior and consent.check(a)
    assert UploadFence.objects.get(pk=prior["credential"]).revision == revision


@pytest.mark.parametrize("name", ["confirmed", "denied"])
def test_already_uploaded_poll_after_disconnect(studio, material, wire, monkeypatch, name):
    from apps.tiktok_inbox import queue
    from apps.tiktok_inbox.models import Transfer

    s = studio
    a, _, url = _pair(s)
    assert base.send(s, a, base.prepare(s, a, material)).status_code == 202
    job = Transfer.objects.get(account_id=a.pk)
    queue.process(job.pk)
    job.refresh_from_db()
    assert job.state == "processing" and wire.calls == ["init", "put"]
    seen = _transport(monkeypatch, name, a.oauth_access_token)
    assert s.client.post(url, secure=True).status_code == 302 and seen == [True]
    base.advance(job)
    assert wire.calls == (["init", "put"] if name == "confirmed" else ["init", "put", "poll"])
    assert job.state == (Transfer.State.AUTHORIZATION if name == "confirmed" else Transfer.State.INBOX)
