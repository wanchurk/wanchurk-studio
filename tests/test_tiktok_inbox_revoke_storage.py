"""Durable revoke claim and database failure boundaries, with only synthetic credentials."""

import pytest
from django.core.exceptions import PermissionDenied
from django.db import DatabaseError, connection, transaction

from apps.social_accounts.models import SocialAccount
from apps.tiktok_inbox import consent
from apps.tiktok_inbox.models import UploadFence, UploadGrant
from tests import test_tiktok_inbox as base
from tests.test_tiktok_inbox_revocation import _pair, _transport

studio = base.studio
pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("phase", ["claim", "transient", "sustained"])
def test_write_boundary(studio, monkeypatch, phase):
    s = studio
    a, b, url = _pair(s)
    key = UploadGrant.objects.get(account=a).credential
    old = base._local_observation(s, a)
    previous = UploadGrant.objects.values().get(account=a)
    captured = []
    calls = _transport(monkeypatch, "confirmed", a.oauth_access_token)

    def fail(execute, sql, params, many, context):
        after = bool(calls)
        if (
            sql.startswith('UPDATE "tiktok_inbox_uploadfence"')
            and (phase == "claim") != after
            and (phase != "transient" or not captured)
        ):
            captured.append(after)
            raise DatabaseError("local persistence unavailable")
        return execute(sql, params, many, context)

    with connection.execute_wrapper(fail):
        resp = s.client.post(url, secure=True)
    assert captured
    if phase == "claim":
        assert resp.status_code == 503 and not calls
        assert SocialAccount.objects.filter(pk=b.pk).exists()
        assert UploadGrant.objects.values().get(account=a) == previous
        assert consent.check(a)
    elif phase == "transient":
        # In-memory positive evidence survives a single lost local write.
        assert resp.status_code == 302 and calls == [True]
        assert not UploadGrant.objects.get(account=a).receipt
        assert not SocialAccount.objects.filter(pk=b.pk).exists()
        with pytest.raises(PermissionDenied), transaction.atomic():
            consent.record(a, old)
    else:
        assert resp.status_code == 503 and calls == [True]
        assert SocialAccount.objects.filter(pk=b.pk).exists()
        assert UploadFence.objects.get(pk=key).revocation == "sending"
        assert s.client.post(url, secure=True).status_code == 409 and calls == [True]
        with pytest.raises(PermissionDenied):
            consent.check(a)
        with pytest.raises(PermissionDenied), transaction.atomic():
            consent.record(a, old)
        with pytest.raises(PermissionDenied):
            base._local_observation(s, a)
        rotated = base.connect(s)
        assert consent.check(rotated)
        assert UploadGrant.objects.get(account=rotated).credential != key


def test_local_deletion_failure_does_not_repeat_remote(studio, monkeypatch):
    s = studio
    a, b, url = _pair(s)
    stale = base._local_observation(s, a)
    calls = _transport(monkeypatch, "confirmed", a.oauth_access_token)

    def fail(*args, **kwargs):
        raise DatabaseError("local deletion failed")

    with monkeypatch.context() as m:
        m.setattr(SocialAccount, "delete", fail)
        with pytest.raises(DatabaseError):
            s.client.post(url, secure=True)
    assert calls == [True] and not UploadGrant.objects.get(account=a).receipt
    assert s.client.post(url, secure=True).status_code == 302 and calls == [True]
    assert not SocialAccount.objects.filter(pk=b.pk).exists()
    renewed = base.connect(s, bearer=a.oauth_access_token)
    assert consent.check(renewed)
    with pytest.raises(PermissionDenied), transaction.atomic():
        consent.record(renewed, stale)
    assert consent.check(renewed)
