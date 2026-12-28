"""Regression coverage for composer ownership, caption intent and review scope."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connections
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.calendar.models import QueueEntry
from apps.composer.models import PlatformPost, PostMedia
from apps.media_library.models import MediaAsset
from apps.social_accounts.models import SocialAccount
from tests import test_telegram_channel as fixtures
from tests.test_telegram_channel import compose, target

api = fixtures.api
bound = fixtures.bound
enabled = fixtures.enabled
ws = fixtures.ws

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def isolated(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    with patch("apps.approvals.services._notify_reviewers"):
        yield


def photo(account, name="one"):
    return MediaAsset.objects.create(
        workspace=account.workspace,
        filename=name + ".jpg",
        media_type="image",
        file=SimpleUploadedFile(name + ".jpg", b"synthetic " + name.encode()),
    )


def sheet(client, account, post=None):
    args = [account.workspace_id]
    if post:
        args.append(post.pk)
    page = client.get(reverse("composer:compose_edit" if post else "composer:compose", args=args))
    assert page.status_code == 200
    return page.context["composer_sheet"]


def pick(client, account, asset, key):
    return client.post(
        reverse("composer:attach_pending_media", args=[account.workspace_id]),
        {"media_asset_id": str(asset.pk)},
        HTTP_X_COMPOSER_SHEET=key,
    )


@pytest.mark.parametrize("case", ["failed", "empty", "deleted", "lost_file", "reopened"])
def test_media_intent_survives_autosave(client, bound, case):
    path = reverse("composer:autosave", args=[bound.workspace_id])
    asset = photo(bound)
    assert client.post(path, {"caption": "Keep"}).status_code == 200
    post = bound.workspace.posts.get()
    reply = client.post(
        reverse("composer:attach_pending_media", args=[bound.workspace_id]),
        {"_autosave_post_id": str(post.pk), "media_asset_id": str(asset.pk)},
    )
    assert reply.status_code == 200 and post.media_attachments.count() == 1
    fields = {"attached_media_ids": str(asset.pk)}
    if case in ("deleted", "reopened"):
        asset.delete()
        if case == "reopened":
            fields = {}
    elif case == "lost_file":
        asset.file.delete(save=False)
    elif case == "failed":
        MediaAsset.objects.filter(pk=asset.pk).update(processing_status="failed")
    else:
        MediaAsset.objects.filter(pk=asset.pk).update(file="")
    res = client.post(
        reverse("composer:save_post_edit", args=[bound.workspace_id, post.pk]),
        {**fields, "caption": "Changed", "selected_accounts": str(bound.pk), "action": "add_to_queue"},
    )
    post.refresh_from_db()
    assert res.status_code in (400, 409) and res.json()["errors"]["telegram"]
    assert (
        post.caption == "Keep"
        and not post.platform_posts.exists()
        and not QueueEntry.objects.filter(post=post).exists()
    )


@pytest.mark.parametrize("action", ["submit_for_approval", "resubmit_for_approval"])
def test_scoped_review_draft_ignores_approved_and_other_draft(client, bound, action):
    tg = target(bound, "approved", "Keep")
    tg.scheduled_at = timezone.now()
    tg.save()
    channel = SocialAccount.objects.create(
        workspace=bound.workspace, platform="facebook", account_platform_id="visible"
    )
    other = SocialAccount.objects.create(
        workspace=bound.workspace, platform="facebook", account_platform_id="unrelated"
    )
    draft = PlatformPost.objects.create(post=tg.post, social_account=channel, status="draft")
    sibling = PlatformPost.objects.create(post=tg.post, social_account=other, status="draft")

    def fields():
        return PlatformPost.objects.filter(pk=tg.pk).values().get()

    before = fields()
    queue = list(QueueEntry.objects.filter(post=tg.post).values())
    when = tg.post.scheduled_at
    result = compose(client, channel, action, draft, account_scope=str(channel.pk), caption="Keep")
    assert result.status_code == 302
    draft.refresh_from_db()
    sibling.refresh_from_db()
    tg.post.refresh_from_db()
    assert fields() == before and draft.status == "pending_review" and sibling.status == "draft"
    assert tg.post.scheduled_at == when and queue == list(QueueEntry.objects.filter(post=tg.post).values())
    assert list(tg.post.approval_actions.values_list("platform_post_id", flat=True)) == [draft.pk]


def test_scoped_autosave_must_not_invalidate_sibling(client, bound):
    tg = target(bound, "approved", "Keep")
    channel = SocialAccount.objects.create(
        workspace=bound.workspace, platform="facebook", account_platform_id="visible"
    )
    PlatformPost.objects.create(post=tg.post, social_account=channel, status="draft")
    resp = client.post(
        reverse("composer:autosave_edit", args=[bound.workspace_id, tg.post_id]),
        {"caption": "Change", "account_scope": str(channel.pk), "selected_accounts": str(channel.pk)},
    )
    tg.refresh_from_db()
    assert resp.status_code in (400, 409) and tg.status == "approved" and tg.effective_caption == "Keep"


@pytest.mark.parametrize("intent", ["empty", "inherit", "custom"])
def test_channel_intent_autosave_preview_reopen_and_queue(client, bound, intent):
    tg = target(bound, "draft", "Shared")
    tg.platform_specific_caption = "old"
    tg.save()
    a = photo(bound)
    PostMedia.objects.create(post=tg.post, media_asset=a, position=0)
    val = {"empty": "", "inherit": None, "custom": "Local"}[intent]
    text = "Shared" if val is None else val
    fields = {
        "caption": "Shared",
        "selected_accounts": str(bound.pk),
        "attached_media_ids": str(a.pk),
        f"caption_mode_{bound.pk}": "inherit" if val is None else "custom",
        f"override_caption_{bound.pk}": val or "",
    }
    resp = client.post(reverse("composer:autosave_edit", args=[bound.workspace_id, tg.post_id]), fields)
    tg.refresh_from_db()
    assert resp.status_code == 200 and tg.platform_specific_caption == val and tg.effective_caption == text
    pg = client.get(reverse("composer:compose_edit", args=[bound.workspace_id, tg.post_id]))
    assert pg.context["channel_captions"] == ({} if val is None else {str(bound.pk): val})
    preview = client.post(
        reverse("composer:preview", args=[bound.workspace_id]), {**fields, "_autosave_post_id": str(tg.post_id)}
    )
    assert preview.context["previews"][0]["caption"] == text
    assert compose(client, bound, "add_to_queue", tg, **fields).status_code == 302
    tg.refresh_from_db()
    assert tg.status == "scheduled" and tg.platform_specific_caption == val and tg.effective_caption == text
    assert QueueEntry.objects.filter(post=tg.post, queue__social_account=bound).count() == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("same", [False, True])
def test_two_connections_one_session(client, bound, same):
    keys = [sheet(client, bound), sheet(client, bound)]
    assert keys[0] != keys[1]
    assets = [photo(bound, k) for k in ("a", "b")]
    gate = Barrier(2)
    for a, k in zip(assets, keys, strict=True):
        assert pick(client, bound, a, k).status_code == 200

    def run(i):
        db = connections["default"]
        c = Client()
        c.cookies = client.cookies.copy()
        try:
            with db.cursor() as cur:
                cur.execute("SELECT pg_backend_pid()")
                pid = cur.fetchone()[0]
            gate.wait(timeout=10)
            n = 0 if same else i
            payload = {
                "caption": str(n),
                "selected_accounts": str(bound.pk),
                "composer_sheet": keys[n],
                "pending_media_ids": str(assets[n].pk),
            }
            url = reverse("composer:autosave" if i == 0 else "composer:save_post", args=[bound.workspace_id])
            if i:
                payload["action"] = "add_to_queue"
            return pid, c.post(url, payload).status_code
        finally:
            db.close()

    with ThreadPoolExecutor(2) as pool:
        rows = list(pool.map(run, range(2)))
    assert rows[0][0] != rows[1][0]
    if same:
        assert sorted(r[1] for r in rows) in ([200, 409], [302, 409])
    else:
        assert [v for _, v in rows] == [200, 302]
    assert bound.workspace.posts.count() == (1 if same else 2)
    for post in bound.workspace.posts.all():
        assert post.media_attachments.get().media_asset_id == assets[int(post.caption)].pk
    assert QueueEntry.objects.filter(post__workspace=bound.workspace).count() == int(rows[1][1] == 302)


def test_separate_sheet_text_only_and_cross_platform(client, bound):
    a, b = sheet(client, bound), sheet(client, bound)
    assert a != b
    asset = photo(bound)
    assert pick(client, bound, asset, a).status_code == 200
    other = SocialAccount.objects.create(workspace=bound.workspace, platform="facebook", account_platform_id="other")
    assert compose(client, other, "save_draft", caption="No image", composer_sheet=b).status_code == 302
    assert not other.platform_posts.get().post.media_attachments.exists()
    assert (
        compose(
            client, bound, "add_to_queue", caption="Image", pending_media_ids=str(asset.pk), composer_sheet=a
        ).status_code
        == 302
    )
    assert bound.platform_posts.get().post.media_attachments.get().media_asset_id == asset.pk


def test_picker_cannot_be_retargeted_after_autosave(client, bound):
    ws_id = bound.workspace_id
    keys = [sheet(client, bound) for _ in range(2)]
    for idx, key in enumerate(keys):
        assert (
            client.post(
                reverse("composer:autosave", args=[ws_id]), {"composer_sheet": key, "caption": f"Page {idx}"}
            ).status_code
            == 200
        )
    left, right = bound.workspace.posts.order_by("caption")
    asset = photo(bound)
    values = {"media_asset_id": str(asset.pk), "_autosave_post_id": str(right.pk)}
    url = reverse("composer:attach_pending_media", args=[ws_id])
    response = client.post(url, values, HTTP_X_COMPOSER_SHEET=keys[0])
    assert response.status_code in (400, 409) and not PostMedia.objects.filter(post__in=[left, right]).exists()
    assert client.post(url, values, HTTP_X_COMPOSER_SHEET=keys[1]).status_code == 200
    assert right.media_attachments.get().media_asset_id == asset.pk and not left.media_attachments.exists()


def test_autosave_deselected_unlinked_channel_stays_deselected(client, bound):
    ws_id = bound.workspace_id
    key = sheet(client, bound)
    values = {
        "composer_sheet": key,
        "caption": "Two",
        "selected_accounts": str(bound.pk),
        f"caption_mode_{bound.pk}": "custom",
        f"override_caption_{bound.pk}": "",
    }
    assert client.post(reverse("composer:autosave", args=[ws_id]), values).status_code == 200
    draft = bound.workspace.posts.get()
    url = reverse("composer:compose_edit", args=[ws_id, draft.pk])
    assert client.get(url).context["channel_captions"] == {str(bound.pk): ""}
    cleared = {"composer_sheet": key, "caption": "Two", "selected_accounts": ""}
    assert client.post(reverse("composer:autosave_edit", args=[ws_id, draft.pk]), cleared).status_code == 200
    page = client.get(url)
    assert (
        not page.context["channel_captions"]
        and not page.context["selected_account_ids"]
        and not draft.platform_posts.exists()
    )


def test_stale_form_after_attachment_added_in_another_copy(client, bound):
    draft = target(bound, "draft", "Same")
    key = sheet(client, bound, draft.post)
    asset = photo(bound)
    assert (
        client.post(
            reverse("composer:attach_media", args=[bound.workspace_id, draft.post_id]),
            {"media_asset_id": str(asset.pk)},
            HTTP_X_COMPOSER_SHEET=key,
        ).status_code
        == 200
    )
    stale = compose(client, bound, "add_to_queue", draft, caption="Same", composer_sheet=key)
    draft.refresh_from_db()
    assert (
        stale.status_code == 400 and draft.status == "draft" and not QueueEntry.objects.filter(post=draft.post).exists()
    )
    assert (
        compose(
            client, bound, "add_to_queue", draft, caption="Same", composer_sheet=key, attached_media_ids=str(asset.pk)
        ).status_code
        == 302
    )
    assert draft.post.media_attachments.get().media_asset_id == asset.pk
