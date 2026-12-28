"""A completed old disconnect must not cascade into a new same-key connection."""

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from django.core.exceptions import PermissionDenied
from django.db import DatabaseError, connection, connections, transaction

from apps.composer.models import PlatformPost, Post
from apps.social_accounts.models import SocialAccount
from apps.tiktok_inbox import consent
from apps.tiktok_inbox.models import UploadFence, UploadGrant
from tests import test_tiktok_inbox as base
from tests.test_tiktok_inbox_revocation import _pair, _stats_error, _transport

studio = base.studio
pytestmark = pytest.mark.django_db(transaction=True)


def _replace(workspace, bearer):
    # A different connection must commit before the stale view takes its final lock.
    try:
        with connection.cursor() as cur:
            cur.execute("SET lock_timeout = '3s'")
        account = base.connect(SimpleNamespace(ws=workspace), bearer=bearer)
        return account.pk, consent.check(account)[1]
    finally:
        connections.close_all()


@pytest.mark.parametrize("wire", ["confirmed", "denied", "redirect", "timeout", "bad", "absent", "unknown", "sql"])
def test_same_key_reconnect_before_final_delete(studio, monkeypatch, record_property, wire):
    shared, departing, url = _pair(studio)
    neighbor = base.connect(studio, remote="other-author")
    other = UploadGrant.objects.values().get(account=neighbor)
    previous = base._local_observation(studio, shared)
    old = UploadGrant.objects.values().get(account=shared)
    key = old["credential"]
    generation = consent.check(departing)[1]
    draft = Post.objects.create(workspace=departing.workspace, author=studio.user, caption="Local draft")
    target = PlatformPost.objects.create(post=draft, social_account=departing)
    confirmed = wire in ("confirmed", "sql")
    stats = _stats_error(monkeypatch, "sql") if wire == "sql" else []
    attempts = _transport(monkeypatch, "confirmed" if confirmed else wire, departing.oauth_access_token)
    original = consent.disconnect_upload
    fresh = []

    def complete(*args, **kwargs):
        result = original(*args, **kwargs)
        assert result and connection.get_autocommit()
        fence = UploadFence.objects.get(pk=key)
        assert fence.revocation == ("applied" if confirmed else "")
        with ThreadPoolExecutor(max_workers=1) as pool:
            task = pool.submit(_replace, departing.workspace, departing.oauth_access_token)
            pk, new_generation = task.result(timeout=10)
        assert pk == departing.pk and new_generation != generation
        grant = UploadGrant.objects.values().get(account_id=pk)
        assert grant["generation"] == new_generation and grant["credential"] == key
        assert not grant["disconnect_key"] and grant["receipt"]
        after = UploadFence.objects.get(pk=key)
        assert not after.revocation and after.revision != fence.revision
        fresh.append((grant, after.revision))
        return result

    monkeypatch.setattr(consent, "disconnect_upload", complete)
    resp = studio.client.post(url, secure=True)
    assert attempts == [True] and len(fresh) == 1
    assert stats == ([True] if wire == "sql" else [])
    assert UploadGrant.objects.values().get(account=neighbor) == other and consent.check(neighbor)
    peer = UploadGrant.objects.values().get(account=shared)
    if confirmed:
        assert peer["generation"] != old["generation"] and not peer["credential"]
        assert not peer["receipt"] and peer["expires_at"] is None
        with pytest.raises(PermissionDenied):
            consent.check(shared)
    else:
        assert peer == old and consent.check(shared)[1] == old["generation"]
    with pytest.raises(PermissionDenied), transaction.atomic():
        consent.record(shared, previous)
    current = SocialAccount.objects.filter(pk=departing.pk).first()
    stored = UploadGrant.objects.filter(account=departing).values().first()
    kept = PlatformPost.objects.filter(pk=target.pk, post=draft, status="draft").exists()
    record_property("audit_form", resp.status_code)
    record_property("audit_revoke_calls", len(attempts))
    record_property("audit_fresh_committed", True)
    record_property("audit_same_epoch_preserved", stored == fresh[0][0])
    record_property("audit_peer_cleared", not peer["receipt"])
    record_property("audit_draft_preserved", kept)
    assert resp.status_code == 409
    assert current and stored == fresh[0][0] and kept
    assert consent.check(current)[1] == stored["generation"]
    assert UploadFence.objects.get(pk=key).revision == fresh[0][1]


@pytest.mark.parametrize("wire", ["confirmed", "denied"])
def test_local_cleanup_reentry_cannot_delete_reconnected_grant(studio, monkeypatch, record_property, wire):
    peer, account, url = _pair(studio)
    calls = _transport(monkeypatch, wire, account.oauth_access_token)

    def fail(*args, **kwargs):
        raise DatabaseError("local delete failed")

    with monkeypatch.context() as patch:
        patch.setattr(SocialAccount, "delete", fail)
        with pytest.raises(DatabaseError):
            studio.client.post(url, secure=True)
    assert calls == [True]
    before = UploadGrant.objects.get(account=account)
    old_peer = UploadGrant.objects.values().get(account=peer)
    assert before.disconnect_key
    original = consent.disconnect_upload
    renewed = []

    def retry(*args, **kwargs):
        result = original(*args, **kwargs)
        assert result and calls == [True]
        with ThreadPoolExecutor(max_workers=1) as pool:
            pk, epoch = pool.submit(_replace, account.workspace, account.oauth_access_token).result(timeout=10)
        assert pk == account.pk and epoch != before.generation
        renewed.append(epoch)
        return result

    monkeypatch.setattr(consent, "disconnect_upload", retry)
    response = studio.client.post(url, secure=True)
    assert calls == [True] and len(renewed) == 1
    assert UploadGrant.objects.values().get(account=peer) == old_peer
    record_property("audit_form", response.status_code)
    record_property("audit_revoke_calls", len(calls))
    record_property("audit_fresh_committed", True)
    assert response.status_code == 409
    account.refresh_from_db()
    assert consent.check(account)[1] == renewed[0]


@pytest.mark.parametrize("wire", ["confirmed", "denied"])
def test_exchange_observation_alone_is_not_a_reconnection(studio, monkeypatch, wire):
    shared, departing, url = _pair(studio)
    calls = _transport(monkeypatch, wire, departing.oauth_access_token)
    original = consent.disconnect_upload

    def observe(*args, **kwargs):
        result = original(*args, **kwargs)
        base._local_observation(studio, shared)
        return result

    monkeypatch.setattr(consent, "disconnect_upload", observe)
    assert studio.client.post(url, secure=True).status_code == 302
    assert calls == [True] and not SocialAccount.objects.filter(pk=departing.pk).exists()
    assert bool(UploadGrant.objects.get(account=shared).receipt) == (wire != "confirmed")
