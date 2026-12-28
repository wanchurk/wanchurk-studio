"""Regression cases for the last review, not just the most recent editor page."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from apps.calendar.services import create_default_queue_and_slots
from apps.calendar.test_bulk_media_revision import png
from apps.composer.models import PlatformPost, Post, PostMedia
from apps.media_library.models import MediaAsset
from apps.social_accounts.models import SocialAccount
from tests import test_draft_review_surfaces as qa
from tests.test_telegram_editor import photo, pick, sheet

pytestmark = pytest.mark.django_db
ws = qa.ws
page = qa.page
local_media = qa.local_media


def required(page):
    workspace = page.workspace
    workspace.approval_workflow_mode = "required_internal"
    workspace.save(update_fields=["approval_workflow_mode"])


def save(client, post, page, action, **extra):
    data = {
        "composer_sheet": sheet(client, page, post),
        "caption": post.caption,
        "title": post.title,
        "first_comment": post.first_comment,
        "selected_accounts": ",".join(
            str(pk) for pk in post.platform_posts.values_list("social_account_id", flat=True)
        ),
        "attached_media_ids": [str(pk) for pk in post.media_attachments.values_list("media_asset_id", flat=True)],
        "action": action,
        **extra,
    }
    return client.post(
        reverse("composer:save_post_edit", args=[page.workspace_id, post.pk]), data, HTTP_HX_REQUEST="true"
    )


def video(page, user, status="approved"):
    required(page)
    page.platform = "youtube"
    page.save(update_fields=["platform"])
    create_default_queue_and_slots(page)
    post = Post.objects.create(workspace=page.workspace, author=user, title="Main title", caption="Original caption")
    asset = MediaAsset.objects.create(
        workspace=page.workspace,
        media_type="video",
        filename="example.mp4",
        file=SimpleUploadedFile("example.mp4", b"video fixture", content_type="video/mp4"),
    )
    PostMedia.objects.create(post=post, media_asset=asset)
    row = PlatformPost.objects.create(
        post=post,
        social_account=page,
        status=status,
        platform_specific_title="Account title",
        platform_specific_first_comment="Approved comment",
        platform_extra={
            "privacy_status": "private",
            "tags": ["blue", "green"],
            "self_declared_made_for_kids": False,
            "thumbnail_asset_id": None,
        },
    )
    return post, row


def before(post):
    return (
        Post.objects.filter(pk=post.pk).values().get(),
        list(post.platform_posts.order_by("pk").values()),
        list(post.media_attachments.order_by("pk").values()),
        list(post.queue_entries.values()),
        list(post.approval_actions.values()),
        list(post.versions.values()),
    )


@pytest.mark.parametrize("verb", ["add_to_queue", "add_to_queue_priority"])
@pytest.mark.parametrize(
    "name,value",
    [
        ("override_title", "New title"),
        ("override_comment", "Changed"),
        ("yt_privacy_status", "public"),
        ("yt_tags", "red"),
        ("yt_made_for_kids", "true"),
        ("override_title", ""),
    ],
)
def test_changed_account_material_never_queued(page, client, user, verb, name, value):
    post, row = video(page, user)
    prior = before(post)
    data = {f"{name}_{page.pk}": value}
    response = save(client, post, page, verb, **data)
    assert response.status_code == 400 and response.json()["errors"]["approval"]
    assert before(post) == prior


@pytest.mark.parametrize("verb", ["add_to_queue", "add_to_queue_priority", "save_draft"])
@pytest.mark.parametrize("explicit", [True, False])
def test_unchanged_or_omitted_controls_preserve_approved_material(client, page, user, verb, explicit):
    post, row = video(page, user)
    extra = row.platform_extra
    form = (
        {
            f"override_title_{page.pk}": row.platform_specific_title,
            f"yt_privacy_status_{page.pk}": "private",
            f"yt_tags_{page.pk}": "blue, green",
        }
        if explicit
        else {}
    )
    response = save(client, post, page, verb, **form)
    row.refresh_from_db()
    assert response.status_code == 204
    assert row.platform_specific_title == "Account title" and row.platform_specific_first_comment == "Approved comment"
    assert row.platform_extra == extra
    if verb == "save_draft":
        assert row.status == "approved" and not post.queue_entries.exists()
    else:
        assert row.status == "scheduled" and post.queue_entries.count() == 1


@pytest.mark.parametrize("field,value", [("override_title", "New"), ("yt_privacy_status", "unlisted")])
@pytest.mark.parametrize("status", ["approved", "scheduled", "pending_client", "pending_review"])
def test_account_material_changes_require_fresh_review(client, page, user, status, field, value):
    post, row = video(page, user, status)
    prior = before(post)
    response = save(client, post, page, "save_draft", **{f"{field}_{page.pk}": value})
    if status == "approved":
        row.refresh_from_db()
        assert response.status_code == 204 and row.status == "pending_review"
        assert (
            row.platform_specific_title if field == "override_title" else row.platform_extra["privacy_status"]
        ) == value
    else:
        assert response.status_code == 400 and before(post) == prior


@pytest.mark.parametrize("operation", ["attach", "remove", "upload"])
@pytest.mark.parametrize("via", ["row", "parent", "queued"])
def test_scheduled_single_target_protects_attachments(client, page, user, operation, via):
    required(page)
    post, row, asset, link = qa.existing(user, page, "scheduled" if via == "row" else "approved")
    future = timezone.now() + timedelta(days=3)
    if via == "row":
        row.scheduled_at = future
        row.save(update_fields=["scheduled_at"])
    elif via == "parent":
        post.scheduled_at = future
        post.save(update_fields=["scheduled_at"])
    else:
        from apps.calendar.models import Queue, QueueEntry

        create_default_queue_and_slots(page)
        QueueEntry.objects.create(queue=Queue.objects.get(social_account=page), post=post, position=1)
    PostMedia.objects.create(post=post, media_asset=photo(page, "second"), position=1)
    pick_asset = photo(page, "third")
    args = [page.workspace_id, post.pk]
    data = {}
    if operation == "remove":
        args.append(link.pk)
    elif operation == "attach":
        data["media_asset_id"] = str(pick_asset.pk)
    else:
        data["file"] = SimpleUploadedFile("third.png", png(), content_type="image/png")
    key = sheet(client, page, post)
    prior = before(post)
    count = MediaAsset.objects.count()
    with patch("apps.media_library.tasks.process_media_asset") as processing:
        resp = client.post(
            reverse("composer:" + operation + "_media" + ("_post" if operation == "upload" else ""), args=args),
            data,
            HTTP_X_COMPOSER_SHEET=key,
            HTTP_X_COMPOSER_TARGETS=str(page.pk),
            HTTP_HX_REQUEST="true",
        )
    assert resp.status_code in (400, 403, 409) and before(post) == prior
    assert MediaAsset.objects.count() == count and not processing.called


@pytest.mark.parametrize("action", ["rendered", "resubmit_for_approval", "submit_for_approval"])
@pytest.mark.parametrize("other_state", ["draft", "changes_requested", "rejected"])
def test_whole_post_review_targets_only_eligible_rows(client, page, user, other_state, action):
    required(page)
    post = Post.objects.create(workspace=page.workspace, author=user, caption="Keep approved copy")
    approved = PlatformPost.objects.create(
        post=post, social_account=page, status="approved", scheduled_at=timezone.now() + timedelta(days=4)
    )
    second = SocialAccount.objects.create(
        workspace=page.workspace, platform="facebook", account_name="Second", account_platform_id="second"
    )
    other = PlatformPost.objects.create(post=post, social_account=second, status=other_state)
    previous = PlatformPost.objects.filter(pk=approved.pk).values().get()
    if action == "rendered":
        html = client.get(reverse("composer:compose_edit", args=[page.workspace_id, post.pk])).content.decode()
        (action,) = [name for name in ("submit_for_approval", "resubmit_for_approval") if f'value="{name}"' in html]
    response = save(client, post, page, action)
    assert response.status_code == 204
    other.refresh_from_db()
    assert other.status == "pending_review" and PlatformPost.objects.filter(pk=approved.pk).values().get() == previous
    assert list(post.approval_actions.values_list("platform_post_id", flat=True)) == [other.pk]


@pytest.mark.parametrize("save_first", [False, True])
def test_two_editors_can_share_unsaved_upload(client, user, page, save_first):
    args = [page.workspace_id]
    with patch("apps.media_library.tasks.process_media_asset"):
        response = client.post(
            reverse("composer:upload_media", args=args),
            {"file": SimpleUploadedFile("library.png", png(), content_type="image/png")},
        )
    assert response.status_code == 200
    asset = MediaAsset.objects.get(pk=response["X-Uploaded-Asset-Id"])
    asset.processing_status = "completed"
    asset.save(update_fields=["processing_status"])
    key = sheet(client, page)
    assert pick(client, page, asset, key).status_code == 200

    def store():
        data = {
            "composer_sheet": key,
            "caption": "Other tab",
            "selected_accounts": str(page.pk),
            "pending_media_ids": [str(asset.pk)],
            "action": "save_draft",
        }
        assert client.post(reverse("composer:save_post", args=args), data, HTTP_HX_REQUEST="true").status_code == 204

    if save_first:
        store()
    response = client.post(reverse("composer:remove_pending_media", args=[*args, asset.pk]), {}, HTTP_HX_REQUEST="true")
    assert (
        response.status_code == 200
        and MediaAsset.objects.filter(pk=asset.pk).exists()
        and asset.file.storage.exists(asset.file.name)
    )
    if not save_first:
        store()
    assert PostMedia.objects.filter(post__caption="Other tab", media_asset=asset).count() == 1


@pytest.mark.parametrize("flag", ["required_internal", "optional", "none"])
@pytest.mark.parametrize("had_approval", [False, True])
def test_failed_delivery_controls_obey_review_history(client, page, user, flag, had_approval):
    post, row = video(page, user, "failed")
    ws = page.workspace
    ws.approval_workflow_mode = flag
    ws.save(update_fields=["approval_workflow_mode"])
    if had_approval:
        post.approval_actions.create(platform_post=row, action="approved", user=user)
    prior = before(post)
    response = save(
        client, post, page, "save_draft", account_scope=str(page.pk), **{f"yt_privacy_status_{page.pk}": "unlisted"}
    )
    if flag == "none" and not had_approval:
        row.refresh_from_db()
        assert (
            response.status_code == 204
            and row.platform_extra["privacy_status"] == "unlisted"
            and row.status == "failed"
        )
    else:
        assert response.status_code == 400 and before(post) == prior


@pytest.mark.parametrize("state", ["scheduled", "pending_client", "on_hold"])
def test_clearing_matching_title_cannot_smuggle_changed_shared_title(client, page, user, state):
    post, row = video(page, user, state)
    row.platform_specific_title = post.title
    row.save(update_fields=["platform_specific_title"])
    prior = before(post)
    response = save(client, post, page, "save_draft", **{"title": "New shared title", f"override_title_{page.pk}": ""})
    assert response.status_code == 400 and before(post) == prior


def test_one_approved_channel_and_two_drafts_have_separate_actions(client, page, user):
    required(page)
    post = Post.objects.create(workspace=page.workspace, author=user, caption="Common")
    signed = PlatformPost.objects.create(
        post=post, social_account=page, status="approved", platform_specific_caption="Keep"
    )
    prior = PlatformPost.objects.filter(pk=signed.pk).values().get()
    editable = []
    for i, state in enumerate(("draft", "changes_requested")):
        second = SocialAccount.objects.create(
            workspace=page.workspace, platform="facebook", account_name=f"Test {i}", account_platform_id=f"test-{i}"
        )
        editable.append(PlatformPost.objects.create(post=post, social_account=second, status=state))
    with patch("apps.approvals.services._notify_reviewers") as notices:
        response = save(client, post, page, "resubmit_for_approval")
    assert response.status_code == 204
    notices.assert_called_once()
    assert set(post.approval_actions.values_list("platform_post_id", "action")) == {
        (editable[0].pk, "submitted"),
        (editable[1].pk, "resubmitted"),
    }
    assert PlatformPost.objects.filter(pk=signed.pk).values().get() == prior
    assert set(post.platform_posts.filter(status="pending_review").values_list("pk", flat=True)) == {
        r.pk for r in editable
    }


@pytest.mark.parametrize("verb", ["add_to_queue", "add_to_queue_priority"])
@pytest.mark.parametrize("platform", ["tiktok", "facebook", "pinterest"])
def test_other_platform_specific_commit_fields(client, user, page, platform, verb):
    post, row = video(page, user)
    page.platform = platform
    page.save(update_fields=["platform"])
    if platform == "pinterest":
        row.platform_extra = {"board_id": "initial"}
        fields = {f"pin_board_id_{page.pk}": "different"}
    elif platform == "tiktok":
        row.platform_extra = {"privacy_level": "SELF_ONLY"}
        fields = {f"tiktok_privacy_level_{page.pk}": "PUBLIC_TO_EVERYONE"}
    else:
        row.platform_extra = {}
        fields = {f"facebook_panel_{page.pk}": "1", f"facebook_post_type_{page.pk}": "reel"}
    row.save(update_fields=["platform_extra"])
    prior = before(post)
    response = save(client, post, page, verb, **fields)
    assert response.status_code == 400 and response.json()["errors"]["approval"] and before(post) == prior
