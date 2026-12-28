"""Cross-path regressions for shared drafts, review stages and attachment edits."""

import re
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.composer.models import PlatformPost, PostMedia
from apps.composer.services import media_intent_error, transition_platform_post
from apps.social_accounts.models import SocialAccount
from tests import test_telegram_channel as fixtures
from tests.test_telegram_editor import photo, sheet

pytestmark = pytest.mark.django_db
ws = fixtures.ws


@pytest.fixture(autouse=True)
def local_only(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    with patch("apps.approvals.services._notify_reviewers"), patch("apps.approvals.services.notify"):
        yield


@pytest.fixture
def page(ws):
    return SocialAccount.objects.create(
        workspace=ws, platform="facebook", account_name="Desk", account_platform_id="desk"
    )


def another(page):
    return SocialAccount.objects.create(workspace=page.workspace, platform="facebook", account_platform_id="two")


def pair(page, user, state="draft"):
    row = fixtures.target(page, state, "Keep the text")
    row.post.author = user
    row.post.scheduled_at = None
    row.post.save()
    return row


def attach_url(row, op, attachment=None):
    args = [row.post.workspace_id, row.post_id]
    if attachment:
        args.append(attachment.pk)
    return reverse("composer:" + op + "_media", args=args)


@pytest.mark.parametrize("operation", ["attach", "remove"])
def test_pre_upgrade_page_cannot_change_a_scheduled_attachment(client, user, page, operation):
    row = pair(page, user, "scheduled")
    row.scheduled_at = timezone.now() + timedelta(days=4)
    row.save()
    post = row.post
    link = PostMedia.objects.create(post=post, media_asset=photo(page))
    snapshot = list(post.media_attachments.values())
    url = attach_url(row, operation, link if operation == "remove" else None)
    form = {} if operation == "remove" else {"media_asset_id": photo(page, "new").pk}
    response = client.post(url, form, HTTP_HX_REQUEST="true", HTTP_HX_CURRENT_URL="https://studio.example.com/compose/")
    assert response.status_code in (400, 403, 409)
    assert list(post.media_attachments.values()) == snapshot
    assert PlatformPost.objects.get(pk=row.pk).scheduled_at == row.scheduled_at


@pytest.mark.parametrize("operation", ["attach", "remove"])
def test_another_document_cannot_overwrite_the_attachment_set(client, user, page, operation):
    row = pair(page, user)
    link = PostMedia.objects.create(post=row.post, media_asset=photo(page))
    old = sheet(client, page, row.post)
    current = sheet(client, page, row.post)
    url = attach_url(row, "attach")
    assert (
        client.post(url, {"media_asset_id": photo(page, "next").pk}, HTTP_X_COMPOSER_SHEET=current).status_code == 200
    )
    snapshot = list(row.post.media_attachments.values())
    form = {} if operation == "remove" else {"media_asset_id": photo(page, "wrong").pk}
    result = client.post(attach_url(row, operation, link if not form else None), form, HTTP_X_COMPOSER_SHEET=old)
    assert result.status_code in (400, 403, 409)
    assert list(row.post.media_attachments.values()) == snapshot
    assert client.post(attach_url(row, "remove", link), HTTP_X_COMPOSER_SHEET=current).status_code == 200


@pytest.mark.parametrize("operation", ["attach", "remove"])
def test_partial_edit_never_erases_the_lost_asset_marker(client, user, page, operation):
    row = pair(page, user)
    first = photo(page)
    PostMedia.objects.create(post=row.post, media_asset=first)
    second = PostMedia.objects.create(post=row.post, media_asset=photo(page, "other"), position=2)
    key = sheet(client, page, row.post)
    first.delete()
    row.post.refresh_from_db()
    assert media_intent_error(row.post)
    before = row.post.editor_state
    form = {} if operation == "remove" else {"media_asset_id": photo(page, "new").pk}
    response = client.post(attach_url(row, operation, second if not form else None), form, HTTP_X_COMPOSER_SHEET=key)
    row.post.refresh_from_db()
    assert response.status_code in (400, 403, 409)
    assert before == row.post.editor_state and media_intent_error(row.post)
    assert list(row.post.media_attachments.values_list("pk", flat=True)) == [second.pk]


def test_legacy_photo_with_empty_primary_cannot_become_a_text_post(page, user):
    row = pair(page, user)
    empty = photo(page)
    empty.file = ""
    empty.save(update_fields=["file"])
    PostMedia.objects.create(post=row.post, media_asset=empty)
    assert "media" not in (row.post.editor_state or {})
    with pytest.raises(ValueError, match="attachment"):
        transition_platform_post(row, "scheduled", scheduled_at=timezone.now() + timedelta(days=2))
    row.refresh_from_db()
    assert row.status == "draft" and not row.scheduled_at and not row.post.queue_entries.exists()


@pytest.mark.parametrize("op", ["submit_for_approval", "resubmit_for_approval"])
@pytest.mark.parametrize("field", ["caption", "first_comment", "title", "tags"])
def test_scoped_review_preserves_the_signed_sibling_base(client, user, page, op, field):
    signed = pair(page, user, "approved")
    sibling = another(page)
    draft = PlatformPost.objects.create(post=signed.post, social_account=sibling, status="draft")
    data = dict(
        account_scope=str(sibling.pk), caption=signed.post.caption, composer_sheet=sheet(client, sibling, signed.post)
    )
    data[field] = "New value"
    before = PlatformPost.objects.filter(pk=signed.pk).values().get()
    original = type(signed.post).objects.filter(pk=signed.post_id).values().get()
    response = fixtures.compose(client, sibling, op, draft, **data)
    assert response.status_code in (400, 409)
    assert PlatformPost.objects.filter(pk=signed.pk).values().get() == before
    assert type(signed.post).objects.filter(pk=signed.post_id).values().get() == original
    assert not signed.post.approval_actions.exists()


@pytest.mark.parametrize(
    ("operation", "desired"),
    [("reject", "rejected"), ("request_changes", "changes_requested"), ("approve", "approved")],
)
def test_portal_only_changes_the_client_stage_without_a_channel(client, page, user, operation, desired):
    target = pair(page, user, "pending_client")
    other = PlatformPost.objects.create(post=target.post, social_account=another(page), status="pending_review")
    snapshot = PlatformPost.objects.filter(pk=other.pk).values().get()
    session = client.session
    session["is_portal_session"] = True
    session["portal_workspace_id"] = str(page.workspace_id)
    session.save()
    html = client.get(reverse("client_portal:approval_queue")).content.decode()
    form = {"comment": "Review"}
    proof = re.search('name="reviewed_bundle" value="([^"]+)"', html)
    if proof:
        form["reviewed_bundle"] = proof.group(1)
    result = client.post(reverse("client_portal:" + operation, args=[target.post_id]), form)
    assert result.status_code == 302
    target.refresh_from_db()
    assert target.status == desired
    assert PlatformPost.objects.filter(pk=other.pk).values().get() == snapshot
