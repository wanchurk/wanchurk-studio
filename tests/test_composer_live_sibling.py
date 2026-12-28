"""A hidden published delivery still owns the same attachments as the queued row."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from apps.calendar.models import Queue, QueueEntry
from apps.calendar.services import create_default_queue_and_slots
from apps.calendar.test_bulk_media_revision import png
from apps.composer.models import PlatformPost, PostMedia
from apps.media_library.models import MediaAsset
from apps.social_accounts.models import SocialAccount
from tests import test_composer_release_boundary as checks
from tests.test_telegram_editor import photo

pytestmark = pytest.mark.django_db
ws = checks.ws
page = checks.page
local_media = checks.local_media


@pytest.mark.parametrize("operation", ["remove", "attach", "upload"])
@pytest.mark.parametrize("scoped", [True, False], ids=["account", "whole"])
@pytest.mark.parametrize("published", [0, 1, 2], ids=["standalone", "live", "two_live"])
def test_only_actual_single_account_queued_post_can_change_media(client, page, user, operation, scoped, published):
    workspace = page.workspace
    assert workspace.approval_workflow_mode == "none"
    parent, queued, first, link = checks.qa.existing(user, page, "scheduled")
    for i in range(published):
        account = SocialAccount.objects.create(
            workspace=workspace,
            platform="facebook",
            account_name=f"Live {i}",
            account_platform_id=f"live-{i}",
        )
        PlatformPost.objects.create(
            post=parent,
            social_account=account,
            status="published",
            published_at=timezone.now() - timedelta(days=1),
            platform_specific_caption=f"Published {i}",
        )
    when = timezone.now() + timedelta(days=3)
    queued.scheduled_at = when
    queued.save(update_fields=["scheduled_at"])
    parent.scheduled_at = when
    parent.save(update_fields=["scheduled_at"])
    create_default_queue_and_slots(page)
    QueueEntry.objects.create(
        queue=Queue.objects.get(social_account=page),
        post=parent,
        position=1,
        assigned_slot_datetime=when,
    )
    second = photo(page, "second")
    PostMedia.objects.create(post=parent, media_asset=second, position=1)
    replacement = photo(page, "new")
    args = [workspace.pk, parent.pk]
    url = reverse("composer:compose_edit", args=args)
    params = {"account": str(page.pk)} if scoped else {}
    response = client.get(url, params)
    assert response.status_code == 200
    # A scheduled row makes this form writable; the attachment guard must
    # still account for the published row outside the active account view.
    assert not response.context["post_is_readonly"]
    issued = response.context["composer_sheet"]
    targets = [str(pk) for pk in response.context["selected_account_ids"]]
    assert issued and str(page.pk) in targets and len(targets) == (1 if scoped else published + 1)
    before = checks.before(parent)
    assert len(before[1]) == published + 1 and len(before[2]) == 2 and len(before[3]) == 1 and not before[4]
    originals = list(MediaAsset.objects.order_by("pk").values())
    data = {}
    if operation == "remove":
        args.append(link.pk)
    elif operation == "attach":
        data["media_asset_id"] = str(replacement.pk)
    else:
        data["file"] = SimpleUploadedFile("third.png", png(), content_type="image/png")
    name = "composer:" + operation + "_media" + ("_post" if operation == "upload" else "")
    # Submit the sheet and target set issued by the actual edit view.
    with patch("apps.media_library.tasks.process_media_asset") as processing:
        result = client.post(
            reverse(name, args=args),
            data,
            HTTP_X_COMPOSER_SHEET=issued,
            HTTP_X_COMPOSER_TARGETS=",".join(targets),
            HTTP_HX_REQUEST="true" if operation != "upload" else "false",
        )
    after = checks.before(parent)
    assert before[1] == after[1] and before[3] == after[3] and before[4] == after[4]
    assert after[0]["scheduled_at"] == when
    assert all(a.file.storage.exists(a.file.name) for a in [first, second, replacement])
    if published:
        assert result.status_code == 403
        assert before == after and not processing.called
        assert originals == list(MediaAsset.objects.order_by("pk").values())
        return
    assert result.status_code == 200
    media = list(parent.media_attachments.order_by("position").values_list("media_asset_id", flat=True))
    if operation == "remove":
        assert media == [second.pk]
    elif operation == "attach":
        assert media == [first.pk, second.pk, replacement.pk]
    else:
        assert media[:2] == [first.pk, second.pk] and len(media) == 3 and processing.called
        assert MediaAsset.objects.get(pk=media[-1]).filename == "third.png"
