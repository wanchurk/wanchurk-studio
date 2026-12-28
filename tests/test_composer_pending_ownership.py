"""A stored queue position is not an approval or a reason to discard a selected cover."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.calendar.models import Queue, QueueEntry
from apps.calendar.services import create_default_queue_and_slots
from apps.calendar.test_bulk_media_revision import png
from apps.composer.models import PostMedia
from apps.media_library.models import MediaAsset
from tests import test_composer_release_boundary as boundary
from tests.test_telegram_editor import photo, sheet

pytestmark = pytest.mark.django_db
ws = boundary.ws
page = boundary.page
local_media = boundary.local_media


@pytest.mark.parametrize("how", ["remove", "attach", "upload"])
@pytest.mark.parametrize(
    "review", ["none", "previous", "required_internal", "optional", "required_internal_and_client"]
)
def test_real_queue_preserves_plain_edits_and_protects_approved_media(client, page, user, how, review):
    post, row, first, link = boundary.qa.existing(user, page, "scheduled")
    second = photo(page, "second")
    PostMedia.objects.create(post=post, media_asset=second, position=1)
    third = photo(page, "third")
    ws = page.workspace
    ws.approval_workflow_mode = "none" if review == "previous" else review
    ws.save(update_fields=["approval_workflow_mode"])
    if review == "previous":
        post.approval_actions.create(platform_post=row, user=user, action="approved")
    scheduled = timezone.now() + timedelta(days=2)
    row.scheduled_at = post.scheduled_at = scheduled
    row.save(update_fields=["scheduled_at"])
    post.save(update_fields=["scheduled_at"])
    create_default_queue_and_slots(page)
    QueueEntry.objects.create(
        queue=Queue.objects.get(social_account=page), post=post, position=1, assigned_slot_datetime=scheduled
    )
    prior = boundary.before(post)
    count = MediaAsset.objects.count()
    args = [page.workspace_id, post.pk]
    data = {}
    if how == "remove":
        args.append(link.pk)
    elif how == "attach":
        data["media_asset_id"] = str(third.pk)
    else:
        data["file"] = SimpleUploadedFile("clip.png", png(), content_type="image/png")
    name = "composer:" + how + "_media" + ("_post" if how == "upload" else "")
    with patch("apps.media_library.tasks.process_media_asset") as processing:
        resp = client.post(
            reverse(name, args=args),
            data,
            HTTP_HX_REQUEST="true",
            HTTP_X_COMPOSER_SHEET=sheet(client, page, post),
            HTTP_X_COMPOSER_TARGETS=str(page.pk),
        )
    after = boundary.before(post)
    if review != "none":
        assert resp.status_code in (400, 403, 409) and prior == after
        assert not processing.called and count == MediaAsset.objects.count()
        return
    assert resp.status_code == 200 and after[3] == prior[3] and after[1] == prior[1]
    assert after[4] == prior[4] and after[0]["scheduled_at"] == scheduled
    media = list(post.media_attachments.order_by("position").values_list("media_asset_id", flat=True))
    if how == "remove":
        assert media == [second.pk]
    elif how == "attach":
        assert media == [first.pk, second.pk, third.pk]
    else:
        assert len(media) == 3 and media[:2] == [first.pk, second.pk]
        assert MediaAsset.objects.get(pk=media[2]).filename == "clip.png" and processing.called


@pytest.mark.parametrize("other_session", [False, True])
@pytest.mark.parametrize("choice", ["cover", "attachment", "browse_only"])
def test_only_a_real_selection_protects_a_fresh_upload(client, page, user, other_session, choice):
    args = [page.workspace_id]
    with patch("apps.media_library.tasks.process_media_asset"):
        upload = client.post(
            reverse("composer:upload_media", args=args),
            {"file": SimpleUploadedFile("library.png", png(), content_type="image/png")},
        )
    assert upload.status_code == 200
    asset = MediaAsset.objects.get(pk=upload["X-Uploaded-Asset-Id"])
    asset.processing_status = "completed"
    asset.save(update_fields=["processing_status"])
    editor = client
    if other_session:
        editor = Client()
        editor.force_login(user)
    picker = editor.get(reverse("composer:thumbnail_picker", args=args))
    assert picker.status_code == 200 and str(asset.pk) in picker.content.decode()
    if choice == "cover":
        response = editor.post(reverse("composer:thumbnail_upload", args=args), {"pick_image_id": str(asset.pk)})
        assert response.status_code == 200 and response.json()["asset_id"] == str(asset.pk)
        assert not PostMedia.objects.filter(media_asset=asset).exists()
    if choice == "attachment":
        assert boundary.pick(editor, page, asset, sheet(editor, page)).status_code == 200
    result = client.post(reverse("composer:remove_pending_media", args=[*args, asset.pk]), {})
    assert result.status_code == 200 and str(asset.pk) not in client.session.get(
        f"pending_media_{page.workspace_id}", []
    )
    retain = choice != "browse_only"
    assert MediaAsset.objects.filter(pk=asset.pk).exists() == retain
    assert asset.file.storage.exists(asset.file.name) == retain
