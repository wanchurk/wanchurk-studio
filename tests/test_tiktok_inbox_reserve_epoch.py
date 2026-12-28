"""Exercise the first revocation lock boundary without timing a database wait."""

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from django.db import connection, connections, transaction

from apps.analytics import tiktok_access
from apps.analytics.models import TikTokStatsGrant
from apps.composer.models import PlatformPost, Post
from apps.social_accounts.models import SocialAccount
from apps.tiktok_inbox import consent
from apps.tiktok_inbox.models import UploadFence, UploadGrant
from providers.types import OAuthTokens
from tests import test_tiktok_inbox as base
from tests.test_tiktok_inbox_revocation import _pair, _transport

studio = base.studio
pytestmark = pytest.mark.django_db(transaction=True)


def _intervene(workspace, account, action):
    try:
        if action == "observe":
            base._local_observation(SimpleNamespace(ws=workspace, org=workspace.organization), account)
        else:
            with transaction.atomic():
                updated = base.connect(SimpleNamespace(ws=workspace), bearer=account.oauth_access_token)
                assert updated.pk == account.pk and updated.account_platform_id == account.account_platform_id
                assert consent.check(updated)
                if action == "rollback":
                    transaction.set_rollback(True)
        assert connection.get_autocommit()
    finally:
        connections.close_all()


@pytest.mark.parametrize("action", ["commit", "first_grant", "rollback", "observe"])
@pytest.mark.parametrize("wire", ["confirmed", "denied", "timeout"])
def test_first_reservation_epoch(studio, monkeypatch, record_property, action, wire):
    peer, account, url = _pair(studio)
    workspace = account.workspace
    bearer = account.oauth_access_token
    grant = UploadGrant.objects.get(account=account)
    if action == "first_grant":
        grant.delete()
    before = None if action == "first_grant" else grant.generation
    draft = Post.objects.create(workspace=workspace, author=studio.user, caption="Local draft")
    link = PlatformPost.objects.create(post=draft, social_account=account)
    tokens = OAuthTokens(access_token=bearer, expires_in=7200, scope="user.info.stats")
    tiktok_access.record_token_scopes("local-demo", tokens, enabled=True)
    attempts = _transport(monkeypatch, wire, bearer)
    models = (SocialAccount, UploadFence, UploadGrant, TikTokStatsGrant, Post, PlatformPost)
    snapshots, writes = [], []

    def snapshot():
        return {model: list(model.objects.order_by("pk").values()) for model in models}

    def before_lock(execute, sql, params, many, context):
        # The view has sampled its binding. Complete the other transaction before
        # the first account lock reads its row. No provider or ORM decisions are mocked.
        if not snapshots and "FOR UPDATE" in sql and f'FROM "{SocialAccount._meta.db_table}"' in sql:
            assert not attempts
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(_intervene, workspace, account, action).result(timeout=10)
            current = SocialAccount.objects.get(pk=account.pk)
            assert current.oauth_access_token == bearer
            generation = consent.check(current)[1]
            assert (generation != before) == (action in ("commit", "first_grant"))
            assert consent.check(peer) and tiktok_access.has_stats_grant("local-demo", bearer)
            snapshots.append((generation, snapshot()))
        if sql.startswith(("UPDATE ", "INSERT ", "DELETE ")) and any(m._meta.db_table in sql for m in models):
            writes.append(True)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(before_lock):
        response = studio.client.post(url, secure=True)
    assert len(snapshots) == 1
    expected, stored = snapshots[0]
    after = snapshot()
    present = SocialAccount.objects.filter(pk=account.pk).exists()
    kept = PlatformPost.objects.filter(pk=link.pk, post=draft, social_account=account, status="draft").exists()
    stats = tiktok_access.has_stats_grant("local-demo", bearer)
    peer_valid = bool(UploadGrant.objects.get(account=peer).receipt)
    record_property("epoch_status", response.status_code)
    record_property("epoch_attempts", len(attempts))
    record_property("epoch_form_valid", all(attempts))
    record_property("epoch_writes", len(writes))
    record_property("epoch_binding", present)
    record_property("epoch_draft", kept)
    record_property("epoch_peer", peer_valid)
    record_property("epoch_stats", stats)
    record_property("epoch_exact", stored == after)
    if action in ("commit", "first_grant"):
        assert response.status_code == 409
        assert not attempts and not writes
        assert present and kept and peer_valid and stats and after == stored
        assert consent.check(SocialAccount.objects.get(pk=account.pk))[1] == expected
        assert consent.check(peer)
    else:
        assert response.status_code == 302 and attempts == [True]
        assert not present and not kept and not Post.objects.filter(pk=draft.pk).exists()
        assert peer_valid == stats == (wire != "confirmed")
