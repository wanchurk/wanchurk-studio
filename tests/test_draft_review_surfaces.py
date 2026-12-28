"""Regular and mixed-platform controls for saved material and editor continuity."""

import json
from unittest.mock import patch

import pytest
from django.template.loader import render_to_string
from django.urls import reverse

from apps.approvals.review import _version
from apps.composer.models import PlatformPost, Post, PostMedia
from apps.media_library.services import ProtectedAssetError, restore_version
from apps.social_accounts.models import SocialAccount
from tests import test_telegram_channel as fixtures
from tests.test_telegram_editor import photo, sheet

pytestmark = pytest.mark.django_db
ws = fixtures.ws
bound = fixtures.bound
api = fixtures.api
enabled = fixtures.enabled


@pytest.fixture(autouse=True)
def local_media(tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path
    with patch("apps.approvals.services.notify"), patch("apps.approvals.services._notify_reviewers"):
        yield


@pytest.fixture
def page(ws):
    return SocialAccount.objects.create(
        workspace=ws, platform="facebook", account_name="News", account_platform_id="page"
    )


def existing(user, page, state="draft"):
    post = Post.objects.create(workspace=page.workspace, author=user, caption="Shared parent")
    pp = PlatformPost.objects.create(post=post, social_account=page, status=state)
    asset = photo(page)
    pm = PostMedia.objects.create(media_asset=asset, post=post)
    return post, pp, asset, pm


def test_first_autosave_offers_a_reopen_target(client, page):
    key = sheet(client, page)
    reply = client.post(
        reverse("composer:autosave", args=[page.workspace_id]), {"composer_sheet": key, "caption": "Draft you can find"}
    )
    assert reply.status_code == 200
    post = page.workspace.posts.get()
    assert not post.platform_posts.exists()
    url = reverse("composer:compose_edit", args=[page.workspace_id, post.pk])
    assert json.loads(reply["HX-Trigger"])["autosaved"].get("reopen") == url
    assert url in reply.content.decode()
    assert "Draft you can find" in client.get(url).content.decode()


@pytest.mark.parametrize("state", ["approved", "draft", "pending_review"])
def test_idle_attachment_baseline_is_not_a_business_edit(client, user, page, state):
    post, pp, asset, _ = existing(user, page, state)
    args = [page.workspace_id, post.pk]
    first = sheet(client, page, post)
    second = sheet(client, page, post)
    before = (
        post.updated_at,
        (post.editor_state or {}).get("writer"),
        (post.editor_state or {}).get("revision"),
        pp.updated_at,
        _version(post, [pp], user.pk),
    )
    for key in [first, second]:
        response = client.post(
            reverse("composer:autosave_edit", args=args),
            {"caption": post.caption, "composer_sheet": key, "attached_media_ids": str(asset.pk)},
        )
        assert response.status_code == 200
        post.refresh_from_db()
        pp.refresh_from_db()
        assert (
            post.updated_at,
            (post.editor_state or {}).get("writer"),
            (post.editor_state or {}).get("revision"),
            pp.updated_at,
            _version(post, [pp], user.pk),
        ) == before
        assert post.editor_state["media"] == [str(asset.pk)]


@pytest.mark.parametrize("saved", [False, True])
def test_picking_the_same_asset_twice_does_not_append_markup(client, user, page, saved):
    asset = photo(page)
    post = Post.objects.create(author=user, workspace=page.workspace, caption="One photo") if saved else None
    key = sheet(client, page, post)
    url = (
        reverse("composer:attach_media", args=[page.workspace_id, post.pk])
        if saved
        else reverse("composer:attach_pending_media", args=[page.workspace_id])
    )
    data = {"media_asset_id": str(asset.pk)}
    pick = client.post(url, data, HTTP_X_COMPOSER_SHEET=key)
    assert pick.status_code == 200 and pick.content.count(b'class="media-thumb"') == 1
    field = "attached_media_ids" if saved else "pending_media_ids"
    repeated = client.post(url, {**data, field: str(asset.pk)}, HTTP_X_COMPOSER_SHEET=key)
    assert repeated.status_code == 204 and not repeated.content
    if saved:
        assert post.media_attachments.count() == 1


@pytest.mark.parametrize("status", ["approved", "scheduled", "pending_client", "pending_review"])
def test_ordinary_sibling_blocks_shared_material_changes(client, user, page, status):
    post, pp, asset, pm = existing(user, page, status)
    sibling = SocialAccount.objects.create(
        workspace=page.workspace, platform="instagram", account_name="Second", account_platform_id="second"
    )
    PlatformPost.objects.create(post=post, social_account=sibling, status="draft")
    before = PlatformPost.objects.filter(pk=pp.pk).values().get()
    response = client.post(
        reverse("composer:attach_media", args=[page.workspace_id, post.pk]),
        {"media_asset_id": str(photo(page, "new").pk)},
        HTTP_X_COMPOSER_SHEET=sheet(client, page, post),
    )
    assert response.status_code in {400, 403, 409}
    assert list(post.media_attachments.values_list("pk", flat=True)) == [pm.pk]
    assert PlatformPost.objects.filter(pk=pp.pk).values().get() == before


@pytest.mark.parametrize("portal", [False, True])
@pytest.mark.parametrize("caption", [None, "", "Account-specific body"])
def test_ordinary_review_rendering_uses_actual_caption(page, user, portal, caption):
    post, pp, _, _ = existing(user, page, "pending_client" if portal else "pending_review")
    pp.platform_specific_caption = caption
    pp.save()
    post.client_pending = portal
    post.is_actionable = True
    template = "client_portal/_client_card.html" if portal else "approvals/partials/_approval_row.html"
    html = render_to_string(
        template, dict(post=post, workspace=page.workspace, can_approve=True, display_timezone="UTC")
    )
    assert ("Shared parent" in html) == (caption is None)
    assert ("Account-specific body" in html) == bool(caption)
    assert ("No caption" in html) == (caption == "")


def test_review_proof_changes_with_material_version(user, page):
    post, pp, asset, _ = existing(user, page, "pending_review")
    initial = _version(post, [pp], user.pk)
    asset.file = "synthetic/changed.jpg"
    asset.save(update_fields=["file"])
    assert _version(post, [pp], user.pk) != initial


@pytest.mark.parametrize("status", ["approved", "pending_client", "pending_review", "scheduled"])
def test_version_restore_checks_non_telegram_use(user, page, status):
    from types import SimpleNamespace

    post, _, asset, _ = existing(user, page, status)
    original = asset.file.name
    version = SimpleNamespace(file=asset.file, version_number=1)
    with (
        patch(
            "apps.media_library.services.create_version", side_effect=AssertionError("must not enter version creation")
        ),
        pytest.raises(ProtectedAssetError),
    ):
        restore_version(asset, version, user)
    asset.refresh_from_db()
    assert asset.file.name == original and post.media_attachments.get().media_asset_id == asset.pk


def test_unsaved_legacy_multiselect_removal_only_replaces_clicked_thumb(client, page):
    picks = [photo(page, s) for s in ("one", "two", "three")]
    for asset in picks:
        add = client.post(
            reverse("composer:attach_pending_media", args=[page.workspace_id]), {"media_asset_id": str(asset.pk)}
        )
        assert add.status_code == 200
    url = reverse("composer:remove_pending_media", args=[page.workspace_id, picks[1].pk])
    removed = client.post(url, {}, HTTP_HX_REQUEST="true", HTTP_HX_TARGET="media-list")
    assert removed.status_code == 200
    assert removed.get("HX-Retarget") == "closest .media-thumb"
    assert removed.get("HX-Reswap") == "outerHTML" and not removed.content
    assert client.session[f"pending_media_{page.workspace_id}"] == [str(picks[i].pk) for i in (0, 2)]


@pytest.mark.parametrize("status", ["approved", "pending_review", "scheduled"])
def test_non_draft_caption_edit_does_not_report_success(client, user, bound, status):
    post = Post.objects.create(workspace=bound.workspace, author=user, caption="Shared parent")
    row = PlatformPost.objects.create(post=post, social_account=bound, status=status, platform_specific_caption="Kept")
    response = client.post(
        reverse("composer:autosave_edit", args=[bound.workspace_id, post.pk]),
        {
            "caption": post.caption,
            "composer_sheet": sheet(client, bound, post),
            "selected_accounts": str(bound.pk),
            f"override_caption_{bound.pk}": "Changed",
        },
    )
    assert response.status_code in (400, 409)
    assert "autosaved" not in response.get("HX-Trigger", "")
    row.refresh_from_db()
    assert row.platform_specific_caption == "Kept" and row.status == status


@pytest.mark.parametrize("state", ["approved", "scheduled"])
@pytest.mark.parametrize("action", ["remove", "upload", "pick"])
def test_ordinary_review_also_blocks_a_telegram_draft(bound, user, client, state, action):
    from datetime import timedelta

    from django.core.files.uploadedfile import SimpleUploadedFile
    from django.utils import timezone

    from apps.calendar.test_bulk_media_revision import png
    from apps.media_library.models import MediaAsset

    page = SocialAccount.objects.create(
        workspace=bound.workspace, platform="facebook", account_name="News", account_platform_id="ordinary-page"
    )
    post, pp, asset, pm = existing(user, page, state)
    pp.scheduled_at = timezone.now() + timedelta(days=1)
    pp.save(update_fields=["scheduled_at"])
    PlatformPost.objects.create(post=post, social_account=bound, status="draft")
    args = [post.workspace_id, post.pk]
    extra = photo(page, "unselected")
    key = client.get(reverse("composer:compose_edit", args=args), {"account": str(bound.pk)}).context["composer_sheet"]

    def snapshot():
        return (
            list(post.platform_posts.order_by("pk").values()),
            list(post.media_attachments.values()),
            list(post.queue_entries.values()),
            MediaAsset.objects.filter(workspace=page.workspace).count(),
            Post.objects.get(pk=post.pk).updated_at,
        )

    before = snapshot()
    if action == "remove":
        url = reverse("composer:remove_media", args=[*args, pm.pk])
        body = {}
    elif action == "pick":
        url = reverse("composer:attach_media", args=args)
        body = {"media_asset_id": str(extra.pk)}
    else:
        url = reverse("composer:upload_media_post", args=args)
        body = {"file": SimpleUploadedFile("extra.png", png(), "image/png")}
    r = client.post(url, body, HTTP_X_COMPOSER_SHEET=key)
    assert r.status_code in {400, 403, 409}
    assert before == snapshot()
