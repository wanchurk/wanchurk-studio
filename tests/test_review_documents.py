"""Normal independent documents observe the state actually reviewed by their owner."""

import re
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from apps.calendar.test_bulk_media_revision import png
from apps.composer.models import PlatformPost, PostMedia
from apps.composer.services import transition_platform_post
from apps.media_library.models import MediaAsset
from apps.members.models import WorkspaceMembership
from tests import test_review_isolation as qa
from tests.test_telegram_editor import photo, sheet

pytestmark = pytest.mark.django_db
local_only = qa.local_only
ws = qa.ws
page = qa.page


def saved(row):
    return (
        list(row.post.media_attachments.order_by("pk").values()),
        list(row.post.platform_posts.order_by("pk").values()),
        list(row.post.queue_entries.values()),
        MediaAsset.objects.count(),
    )


@pytest.mark.parametrize("op", ["old-upload", "new-upload", "remove", "pick"])
def test_draft_tab_cannot_modify_attachments_after_scheduling(client, page, user, op):
    row = qa.pair(page, user)
    link = PostMedia.objects.create(post=row.post, media_asset=photo(page))
    extra = photo(page, "new")
    token = sheet(client, page, row.post)
    due = timezone.now() + timedelta(days=2)
    transition_platform_post(row, "scheduled", scheduled_at=due)
    before = saved(row)
    with patch("apps.media_library.tasks.process_media_asset") as processing:
        if op == "remove":
            result = client.post(qa.attach_url(row, "remove", link), HTTP_X_COMPOSER_SHEET=token)
        elif op == "pick":
            result = client.post(
                qa.attach_url(row, "attach"), {"media_asset_id": extra.pk}, HTTP_X_COMPOSER_SHEET=token
            )
        else:
            headers = {} if op == "old-upload" else {"HTTP_X_COMPOSER_SHEET": token}
            result = client.post(
                reverse("composer:upload_media_post", args=[page.workspace_id, row.post_id]),
                {"file": SimpleUploadedFile("new.png", png(), "image/png")},
                **headers,
            )
    assert result.status_code in (400, 403, 409)
    assert not processing.called and saved(row) == before
    row.refresh_from_db()
    assert row.scheduled_at == due and row.status == "scheduled"


def test_explicit_fresh_edit_on_ordinary_draft_still_accepts_upload(client, page, user):
    row = qa.pair(page, user)
    token = sheet(client, page, row.post)
    with patch("apps.media_library.tasks.process_media_asset"):
        result = client.post(
            reverse("composer:upload_media_post", args=[page.workspace_id, row.post_id]),
            {"file": SimpleUploadedFile("new.png", png(), "image/png")},
            HTTP_X_COMPOSER_SHEET=token,
        )
    assert result.status_code == 200
    assert row.post.media_attachments.get().media_asset.filename == "new.png"


@pytest.mark.parametrize("state", ["on_hold", "approved"])
def test_portal_has_one_card_and_one_control_for_mixed_parent(client, page, user, state):
    target = qa.pair(page, user, "pending_client")
    other = PlatformPost.objects.create(post=target.post, social_account=qa.another(page), status=state)
    before = PlatformPost.objects.filter(pk=other.pk).values().get()
    s = client.session
    s["is_portal_session"] = True
    s["portal_workspace_id"] = str(page.workspace_id)
    s.save()
    doc = client.get(reverse("client_portal:approval_queue")).content.decode()
    assert doc.count(f'id="client-proof-{target.post_id}"') == 1
    assert doc.count(reverse("client_portal:approve", args=[target.post_id])) == 1
    assert PlatformPost.objects.filter(pk=other.pk).values().get() == before


@pytest.mark.parametrize(
    "action,expected",
    [
        ("approve", "approved"),
        ("reject", "rejected"),
        ("request_changes", "changes_requested"),
        ("bulk-approve", "approved"),
        ("bulk-reject", "rejected"),
    ],
)
def test_client_calendar_targets_only_the_displayed_client_stage(client, page, user, action, expected):
    WorkspaceMembership.objects.filter(workspace=page.workspace, user=user).update(workspace_role="client")
    target = qa.pair(page, user, "pending_client")
    other = PlatformPost.objects.create(post=target.post, social_account=qa.another(page), status="pending_review")
    before = PlatformPost.objects.filter(pk=other.pk).values().get()
    response = client.get(reverse("calendar:publish_tab_approvals", args=[page.workspace_id]))
    assert response.status_code == 200
    item = next(p for p in response.context["posts"] if p.pk == target.post_id)
    assert [p.status for p in item.platform_posts.all() if p.in_approval_scope] == ["pending_client"]
    controls = re.findall('name="reviewed_bundle" value="([^"]+)"', response.content.decode())
    assert len(controls) == 1
    form = {"reviewed_bundle": controls[0], "comment": "Review"}
    if action.startswith("bulk-"):
        form.update(action=action.split("-")[1], post_ids=[str(target.post_id)])
        url = reverse("approvals:bulk_action", args=[page.workspace_id])
    else:
        url = reverse("approvals:" + action, args=[page.workspace_id, target.post_id])
    assert client.post(url, form).status_code == 204
    target.refresh_from_db()
    assert target.status == expected and PlatformPost.objects.filter(pk=other.pk).values().get() == before


def test_client_calendar_does_not_offer_internal_only_row(client, page, user):
    WorkspaceMembership.objects.filter(workspace=page.workspace, user=user).update(workspace_role="client")
    target = qa.pair(page, user, "pending_review")
    response = client.get(reverse("calendar:publish_tab_approvals", args=[page.workspace_id]))
    assert response.status_code == 200
    assert not any(row.pk == target.post_id for row in response.context["posts"])
    assert b'name="reviewed_bundle"' not in response.content


@pytest.mark.parametrize("keep_one", [True, False])
def test_missing_attachment_requires_explicit_usable_replacement_from_reopened_draft(client, page, user, keep_one):
    row = qa.pair(page, user)
    keep = photo(page, "retained") if keep_one else None
    lost = photo(page, "removed")
    replacement = photo(page, "replacement")
    bad = photo(page, "unready")
    MediaAsset.objects.filter(pk=bad.pk).update(processing_status="failed")
    if keep:
        PostMedia.objects.create(post=row.post, media_asset=keep, position=0)
    PostMedia.objects.create(post=row.post, media_asset=lost, position=1)
    row.post.editor_state = {"media": sorted(str(asset.pk) for asset in [keep, lost] if asset)}
    row.post.save(update_fields=["editor_state"])
    lost.delete()
    view = client.get(reverse("composer:compose_edit", args=[page.workspace_id, row.post_id]))
    assert view.status_code == 200 and b'id="replace-missing-media"' in view.content
    headers = {"HTTP_X_COMPOSER_SHEET": view.context["composer_sheet"]}
    before = saved(row)
    url = qa.attach_url(row, "attach")
    assert client.post(url, {"media_asset_id": replacement.pk}, **headers).status_code in (400, 403, 409)
    assert saved(row) == before
    for asset in [bad, keep] if keep else [bad]:
        assert client.post(url, {"media_asset_id": asset.pk, "replace_missing_media": "1"}, **headers).status_code in (
            400,
            403,
            409,
        )
        assert saved(row) == before
    result = client.post(url, {"media_asset_id": replacement.pk, "replace_missing_media": "1"}, **headers)
    assert result.status_code == 200
    row.post.refresh_from_db()
    expected = [keep.pk, replacement.pk] if keep else [replacement.pk]
    assert list(row.post.media_attachments.order_by("position").values_list("media_asset_id", flat=True)) == expected
    assert row.post.editor_state["media"] == sorted(map(str, expected))
    assert not row.post.queue_entries.exists()
    next_page = client.get(reverse("composer:compose_edit", args=[page.workspace_id, row.post_id]))
    assert b'id="replace-missing-media"' not in next_page.content


@pytest.mark.parametrize("override", [None, "", "Specific"])
def test_disconnected_channel_preserves_existing_caption_choice_in_editor(client, page, user, override):
    from apps.social_accounts.models import SocialAccount

    channel = SocialAccount.objects.create(
        workspace=page.workspace,
        platform="telegram",
        account_platform_id="offline-channel",
        account_name="Offline",
        connection_status="error",
    )
    row = qa.pair(channel, user)
    row.platform_specific_caption = override
    row.save(update_fields=["platform_specific_caption"])
    view = client.get(reverse("composer:compose_edit", args=[page.workspace_id, row.post_id]))
    assert view.status_code == 200
    key = str(channel.pk)
    assert key in view.context["selected_account_ids"]
    assert not any(account.pk == channel.pk for account in view.context["social_accounts"])
    assert view.context["char_limits"].get(key, {}).get("platform") == "telegram"
    assert view.context["channel_captions"] == ({key: override} if override is not None else {})


def test_pending_preview_preserves_the_visible_order_of_library_picks(client, page):
    a, b = photo(page, "earlier"), photo(page, "later")
    proof = sheet(client, page)
    for pair in [[a, b], [b, a]]:
        response = client.post(
            reverse("composer:preview", args=[page.workspace_id]),
            {"selected_accounts": str(page.pk), "pending_media_ids": [str(item.pk) for item in pair]},
            HTTP_X_COMPOSER_SHEET=proof,
        )
        assert response.status_code == 200
        assert [m["filename"] for m in response.context["media_items"]] == [item.filename for item in pair]
