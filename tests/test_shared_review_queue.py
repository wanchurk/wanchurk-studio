"""The exact approved text must survive a same-form save or queue action."""

import pytest
from django.urls import reverse

from apps.calendar.services import create_default_queue_and_slots
from apps.composer.models import PlatformPost, Post, PostMedia
from apps.composer.services import media_intent_error
from apps.media_library.models import MediaAsset
from tests import test_editor_material_scope as qa
from tests.test_telegram_editor import sheet

pytestmark = pytest.mark.django_db
ws = qa.ws
page = qa.page
local_media = qa.local_media


def post_form(client, page, post, action, caption):
    args = [page.workspace_id, post.pk]
    verb = "autosave_edit" if action == "autosave" else "save_post_edit"
    data = {
        "composer_sheet": sheet(client, page, post),
        "caption": caption,
        "action": action,
        "selected_accounts": ",".join(str(p.social_account_id) for p in post.platform_posts.all()),
        "attached_media_ids": [str(k) for k in post.media_attachments.values_list("media_asset_id", flat=True)],
    }
    return client.post(reverse("composer:" + verb, args=args), data, HTTP_HX_REQUEST="true")


@pytest.mark.parametrize("action", ["add_to_queue", "add_to_queue_priority"])
@pytest.mark.parametrize("changed", [True, False])
@pytest.mark.parametrize("mode", ["required_internal", "required_internal_and_client"])
def test_both_queues_validate_current_body_before_any_write(client, user, page, action, changed, mode):
    ws = page.workspace
    ws.approval_workflow_mode = mode
    ws.save(update_fields=["approval_workflow_mode"])
    create_default_queue_and_slots(page)
    post = Post.objects.create(workspace=ws, author=user, caption="Approved text")
    row = PlatformPost.objects.create(post=post, social_account=page, status="approved")
    before = Post.objects.filter(pk=post.pk).values().get(), PlatformPost.objects.filter(pk=row.pk).values().get()
    response = post_form(client, page, post, action, "New text" if changed else post.caption)
    if changed:
        assert response.status_code == 400 and "approval" in response.json()["errors"]
        assert not post.queue_entries.exists() and not post.versions.exists()
        assert before == (
            Post.objects.filter(pk=post.pk).values().get(),
            PlatformPost.objects.filter(pk=row.pk).values().get(),
        )
    else:
        row.refresh_from_db()
        assert (
            response.status_code == 204
            and post.queue_entries.count() == 1
            and row.status == "scheduled"
            and row.scheduled_at
        )


@pytest.mark.parametrize("action", ["save_draft", "autosave"])
@pytest.mark.parametrize("fixed", ["", "Independent", "Shared parent"])
def test_shared_edit_reopens_only_inheriting_row(client, user, page, action, fixed):
    post, one, other = qa.ordinary_pair(page, user, "approved", "approved")
    other.platform_specific_caption = fixed
    other.save(update_fields=["platform_specific_caption"])
    before = PlatformPost.objects.filter(pk=other.pk).values().get()
    response = post_form(client, page, post, action, "Replacement shared body")
    post.refresh_from_db()
    one.refresh_from_db()
    other.refresh_from_db()
    assert response.status_code in {200, 204} and post.caption == "Replacement shared body"
    assert one.status == "pending_review" and one.effective_caption == post.caption
    assert other.status == "approved" and other.effective_caption == fixed
    assert PlatformPost.objects.filter(pk=other.pk).values().get() == before


@pytest.mark.parametrize("idle", [False, True])
def test_legacy_video_stays_eligible_after_unedited_manual_save(client, page, user, idle):
    page.platform = "youtube"
    page.save(update_fields=["platform"])
    post, one, clip, _ = qa.fixtures.existing(user, page, "scheduled")
    clip.media_type = "video"
    clip.processing_status = "completed"
    clip.save(update_fields=["media_type", "processing_status"])
    unused = MediaAsset.objects.create(workspace=page.workspace, media_type="image", filename="unused.jpg")
    leftover = PostMedia.objects.create(post=post, media_asset=unused, position=2)
    assert not media_intent_error(post)
    key = sheet(client, page, post)
    args = [page.workspace_id, post.pk]
    data = {
        "composer_sheet": key,
        "selected_accounts": str(page.pk),
        "caption": post.caption,
        "attached_media_ids": [str(clip.pk), str(unused.pk)],
    }
    if idle:
        assert client.post(reverse("composer:autosave_edit", args=args), data).status_code == 200
        post.refresh_from_db()
        assert not media_intent_error(post)
    res = client.post(
        reverse("composer:save_post_edit", args=args), dict(data, action="save_draft"), HTTP_HX_REQUEST="true"
    )
    assert res.status_code in {200, 204}
    post.refresh_from_db()
    one.refresh_from_db()
    assert one.status == "scheduled" and not media_intent_error(post)
    assert sorted(post.editor_state["media"]) == sorted(data["attached_media_ids"])
    leftover.delete()
    assert media_intent_error(post)


@pytest.mark.parametrize("action", ["save_draft", "autosave"])
@pytest.mark.parametrize("state", ["pending_client", "scheduled", "on_hold"])
@pytest.mark.parametrize("overridden", [False, True])
def test_required_review_does_not_change_effective_text_after_internal_signoff(
    client, user, page, action, state, overridden
):
    ws = page.workspace
    ws.approval_workflow_mode = "required_internal_and_client"
    ws.save(update_fields=["approval_workflow_mode"])
    post, one, other = qa.ordinary_pair(page, user, "draft", state)
    if overridden:
        other.platform_specific_caption = "Previously signed"
        other.save(update_fields=["platform_specific_caption"])
    before = PlatformPost.objects.filter(pk=other.pk).values().get()
    old = Post.objects.filter(pk=post.pk).values().get()
    text = other.effective_caption
    response = post_form(client, page, post, action, "Revised after internal sign-off")
    post.refresh_from_db()
    other.refresh_from_db()
    if overridden:
        assert response.status_code in (200, 204) and post.caption == "Revised after internal sign-off"
    else:
        assert response.status_code in (400, 409)
        assert Post.objects.filter(pk=post.pk).values().get() == old
        assert not post.versions.exists()
    assert other.effective_caption == text and PlatformPost.objects.filter(pk=other.pk).values().get() == before


@pytest.mark.parametrize("action", ["add_to_queue", "add_to_queue_priority"])
@pytest.mark.parametrize("body", ["", "Independent"])
def test_queue_does_not_require_new_approval_for_unused_parent_caption(client, user, page, action, body):
    ws = page.workspace
    ws.approval_workflow_mode = "required_internal_and_client"
    ws.save(update_fields=["approval_workflow_mode"])
    create_default_queue_and_slots(page)
    post = Post.objects.create(workspace=ws, author=user, caption="Old")
    row = PlatformPost.objects.create(post=post, social_account=page, status="approved", platform_specific_caption=body)
    response = post_form(client, page, post, action, "Updated but not inherited")
    row.refresh_from_db()
    post.refresh_from_db()
    assert response.status_code == 204 and row.status == "scheduled" and row.effective_caption == body
    assert post.queue_entries.count() == 1 and row.scheduled_at and post.caption == "Updated but not inherited"
