"""Old forms, stale media and cross-channel review: no live platform clients."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone

from apps.api.routers import posts
from apps.api.schemas import UpdatePostRequest
from apps.calendar.models import Queue, QueueEntry
from apps.composer.models import PlatformPost, PostMedia
from apps.composer.services import clone_post
from apps.media_library.models import MediaAsset
from apps.social_accounts.models import SocialAccount
from tests import test_telegram_channel as fixtures
from tests.test_telegram_editor import photo, sheet

pytestmark = pytest.mark.django_db
api = fixtures.api
bound = fixtures.bound
enabled = fixtures.enabled
ws = fixtures.ws


@pytest.fixture(autouse=True)
def local_media(tmp_path, settings):
    settings.MEDIA_ROOT = tmp_path
    with patch("apps.approvals.services._notify_reviewers"):
        yield


@pytest.mark.parametrize("verb", ["autosave", "add_to_queue", "save_draft"])
@pytest.mark.parametrize("platform", ["telegram", "facebook"])
def test_unsaved_pre_upgrade_tab_cannot_consume_pending(client, bound, platform, verb):
    # No request to the upgraded GET. Preserve the exact pre-deploy session state.
    acct = (
        bound
        if platform == "telegram"
        else SocialAccount.objects.create(workspace=bound.workspace, platform="facebook", account_platform_id="page")
    )
    if platform == "facebook":
        from apps.calendar.services import create_default_queue_and_slots

        create_default_queue_and_slots(acct)
    a = photo(bound)
    key = f"pending_media_{bound.workspace_id}"
    session = client.session
    session[key] = [str(a.pk)]
    session.save()
    path = reverse("composer:autosave" if verb == "autosave" else "composer:save_post", args=[bound.workspace_id])
    fields = {"caption": "Plain", "selected_accounts": str(acct.pk)}
    if verb != "autosave":
        fields["action"] = verb
    response = client.post(path, fields, HTTP_HX_REQUEST="true")
    assert (
        response.status_code in (400, 409)
        or not PostMedia.objects.filter(post__workspace=bound.workspace, media_asset=a).exists()
    )
    # Older tabs render their local formError behind the fixed action bar.
    # Require the page's existing, visible toast as well as a non-success response.
    import json

    assert response.status_code == 400 and not bound.workspace.posts.exists()
    toast = json.loads(response["HX-Trigger"])["showToast"]
    assert toast["tone"] == "error" and "attachment" in toast["title"] and "reload" in toast["title"]
    assert client.session[key] == [str(a.pk)]
    assert not QueueEntry.objects.filter(
        post__workspace=bound.workspace, post__media_attachments__media_asset=a
    ).exists()


@pytest.mark.parametrize("source", ["clone", "existing"])
@pytest.mark.parametrize("way", ["drag", "bulk", "queue"])
@pytest.mark.parametrize("state", ["deleted", "failed", "file_missing", "valid"])
def test_restored_media_intent(client, user, bound, source, way, state):
    pp = fixtures.target(bound, "draft", "Initial")
    parent = pp.post
    parent.author = user
    parent.scheduled_at = None
    parent.save()
    a = photo(bound)
    PostMedia.objects.create(post=parent, media_asset=a, position=0)
    if source == "clone":
        parent = clone_post(parent, author=user)
        pp = parent.platform_posts.get()
    uid = bound.workspace_id
    key = sheet(client, bound, parent)
    fields = {
        "caption": "Edited",
        "composer_sheet": key,
        "attached_media_ids": str(a.pk),
        "selected_accounts": str(bound.pk),
    }
    assert client.post(reverse("composer:autosave_edit", args=[uid, parent.pk]), fields).status_code == 200
    if state == "deleted":
        a.delete()
    if state == "failed":
        MediaAsset.objects.filter(pk=a.pk).update(processing_status="failed")
    if state == "file_missing":
        a.file.delete(save=False)
    if way == "queue":
        data = {"composer_sheet": sheet(client, bound, parent), "caption": "Edited"}
        if state != "deleted":
            data["attached_media_ids"] = str(a.pk)
        res = fixtures.compose(client, bound, "add_to_queue", pp, **data)
    elif way == "drag":
        res = client.post(
            reverse("calendar:reschedule", args=[uid]),
            {"platform_post_id": str(pp.pk), "new_datetime": (timezone.now() + timedelta(days=3)).isoformat()},
        )
    else:
        res = client.post(
            reverse("calendar:bulk_platform_action", args=[uid]),
            {"action": "publish", "platform_post_ids": [str(pp.pk)]},
        )
    pp.refresh_from_db()
    parent.refresh_from_db()
    if state == "valid":
        assert (
            res.status_code in (200, 204, 302)
            and pp.status == "scheduled"
            and parent.media_attachments.get().media_asset_id == a.pk
        )
    else:
        assert (
            res.status_code in (400, 409) and pp.status == "draft" and not pp.scheduled_at and not parent.scheduled_at
        )
        assert not QueueEntry.objects.filter(post=parent).exists()


@pytest.mark.parametrize("action", ["submit_for_approval", "resubmit_for_approval", "save_draft"])
def test_unscoped_stale_page_cannot_discard_approved_sibling(client, bound, action):
    other = SocialAccount.objects.create(workspace=bound.workspace, platform="facebook", account_platform_id="page")
    draft = fixtures.target(other, "draft", "Original")
    parent = draft.post
    key = sheet(client, other, parent)
    moment = timezone.now() + timedelta(days=3)
    approved = PlatformPost.objects.create(
        post=parent, social_account=bound, status="approved", scheduled_at=moment, platform_specific_caption="Signed"
    )
    queue = Queue.objects.get(workspace=bound.workspace, social_account=bound)
    entry = QueueEntry.objects.create(queue=queue, post=parent, assigned_slot_datetime=moment, position=1)

    def state():
        return list(PlatformPost.objects.filter(pk=approved.pk).values()), list(
            QueueEntry.objects.filter(pk=entry.pk).values()
        )

    before = state()
    assert before[0] and before[1]
    response = fixtures.compose(client, other, action, draft, caption="Original", composer_sheet=key)
    assert response.status_code in (400, 409) and state() == before
    draft.refresh_from_db()
    assert draft.status == "draft" and not parent.approval_actions.exists()


def test_disabled_channel_api_replacement_keeps_facebook_editable(client, ws, user, settings):
    assert not settings.STUDIO_TELEGRAM_ENABLED
    acct = SocialAccount.objects.create(workspace=ws, platform="facebook", account_platform_id="ordinary")
    old = photo(acct)
    new = photo(acct, "second")
    key = sheet(client, acct)
    assert (
        fixtures.compose(
            client, acct, "save_draft", caption="Before", composer_sheet=key, pending_media_ids=str(old.pk)
        ).status_code
        == 302
    )
    post = acct.platform_posts.get().post
    request = RequestFactory().patch("/")
    request.user = user
    with (
        patch.object(posts, "enforce_http_rate_limits"),
        patch.object(posts, "_require_perm"),
        patch.object(posts, "_get_workspace_post", return_value=post),
        patch.object(posts, "log_audit_entry"),
        patch.object(posts, "_post_to_response"),
    ):
        posts.update(request, post.pk, UpdatePostRequest(media_asset_ids=[new.pk]))
    assert post.media_attachments.get().media_asset_id == new.pk
    response = client.post(
        reverse("composer:autosave_edit", args=[ws.pk, post.pk]),
        {
            "caption": "After",
            "composer_sheet": sheet(client, acct, post),
            "selected_accounts": str(acct.pk),
            "attached_media_ids": str(new.pk),
        },
    )
    post.refresh_from_db()
    assert (
        response.status_code == 200
        and post.caption == "After"
        and post.media_attachments.get().media_asset_id == new.pk
    )


@pytest.mark.parametrize("verb", ["add_to_queue", "add_to_queue_priority", "autosave", "save_draft"])
def test_explicit_legacy_attachment_positive(client, ws, verb):
    from apps.calendar.services import create_default_queue_and_slots

    acct = SocialAccount.objects.create(workspace=ws, platform="facebook", account_platform_id="old")
    create_default_queue_and_slots(acct)
    picked = photo(acct)
    unrelated = photo(acct, "other")
    session = client.session
    key = f"pending_media_{ws.pk}"
    session[key] = [str(unrelated.pk), str(picked.pk)]
    session.save()
    path = reverse("composer:autosave" if verb == "autosave" else "composer:save_post", args=[ws.pk])
    data = {"caption": "Own", "selected_accounts": str(acct.pk), "pending_media_ids": str(picked.pk)}
    if verb != "autosave":
        data["action"] = verb
    res = client.post(path, data, HTTP_HX_REQUEST="true")
    assert res.status_code in (200, 204)
    saved = ws.posts.get()
    assert saved.media_attachments.get().media_asset_id == picked.pk
    assert client.session[key] == [str(unrelated.pk)]
    assert saved.queue_entries.count() == int(verb.startswith("add_to_queue"))


@pytest.mark.parametrize("verb", ["add_to_queue", "add_to_queue_priority"])
@pytest.mark.parametrize("legacy", [True, False])
def test_queue_full_leaves_original_sheet_and_all_picks_retryable(client, ws, verb, legacy):
    from apps.calendar.services import create_default_queue_and_slots

    acct = SocialAccount.objects.create(workspace=ws, platform="facebook", account_platform_id="ordinary")
    create_default_queue_and_slots(acct)
    assert acct.posting_slots.update(is_active=False) > 0
    own = photo(acct)
    other = photo(acct, "other")
    key = f"pending_media_{ws.pk}"
    before = [str(other.pk), str(own.pk)]
    session = client.session
    session[key] = before
    session.save()
    data = {"caption": "Own", "selected_accounts": str(acct.pk), "action": verb, "pending_media_ids": str(own.pk)}
    if not legacy:
        data["composer_sheet"] = sheet(client, acct)
    url = reverse("composer:save_post", args=[ws.pk])
    rejected = client.post(url, data, HTTP_HX_REQUEST="true")
    assert rejected.status_code == 400 and "queue" in rejected.json()["errors"]
    assert not ws.posts.exists() and not QueueEntry.objects.filter(post__workspace=ws).exists()
    assert client.session[key] == before
    acct.posting_slots.update(is_active=True)
    assert client.post(url, data, HTTP_HX_REQUEST="true").status_code == 204
    draft = ws.posts.get()
    assert draft.queue_entries.count() == 1 and draft.media_attachments.get().media_asset_id == own.pk
    assert client.session[key] == ([str(other.pk)] if legacy else before)


@pytest.mark.parametrize("stage", ["fresh", "after_autosave", "reopen"])
@pytest.mark.parametrize("legacy", [True, False])
@pytest.mark.parametrize("failure", ["deleted", "missing", "failed"])
def test_plain_platform_does_not_silently_drop_photo(client, ws, stage, legacy, failure):
    from apps.calendar.services import create_default_queue_and_slots

    acct = SocialAccount.objects.create(workspace=ws, platform="facebook", account_platform_id="with-photo")
    create_default_queue_and_slots(acct)
    a = photo(acct)
    mid = str(a.pk)
    fields = {"caption": "Body", "selected_accounts": str(acct.pk), "pending_media_ids": mid}
    if legacy:
        session = client.session
        session[f"pending_media_{ws.pk}"] = [mid]
        session.save()
    else:
        fields["composer_sheet"] = sheet(client, acct)
    path = reverse("composer:save_post", args=[ws.pk])
    if stage != "fresh":
        assert client.post(reverse("composer:autosave", args=[ws.pk]), fields).status_code == 200
        post = ws.posts.get()
        assert post.media_attachments.get().media_asset_id == a.pk
        fields["attached_media_ids"] = fields.pop("pending_media_ids")
        path = reverse("composer:save_post_edit", args=[ws.pk, post.pk])
    if failure == "deleted":
        a.delete()
    elif failure == "failed":
        MediaAsset.objects.filter(pk=a.pk).update(processing_status="failed")
    else:
        a.file.delete(save=False)
    if stage == "reopen":
        fields["composer_sheet"] = sheet(client, acct, post)
        if failure == "deleted":
            fields.pop("attached_media_ids")
    res = client.post(path, dict(fields, action="add_to_queue"), HTTP_HX_REQUEST="true")
    assert res.status_code == 400 and "attachment" in str(res.json()["errors"]).lower()
    assert (
        not QueueEntry.objects.filter(post__workspace=ws).exists()
        and not PlatformPost.objects.filter(post__workspace=ws).exists()
    )
    assert ws.posts.count() == int(stage != "fresh")


@pytest.mark.parametrize("portal", [False, True])
@pytest.mark.parametrize("own", [None, "", "Private & <signed>"])
def test_channel_review_shows_only_effective_review_material(bound, portal, own):
    from django.template.loader import render_to_string

    state = "pending_client" if portal else "pending_review"
    pp = fixtures.target(bound, state, "Shared draft")
    pp.platform_specific_caption = own
    pp.save()
    post = pp.post
    post.client_pending = portal
    post.is_actionable = True
    other = SocialAccount.objects.create(
        workspace=bound.workspace, platform="telegram", account_platform_id="other", account_name="Other channel"
    )
    PlatformPost.objects.create(
        post=post, social_account=other, status="draft", platform_specific_caption="NOT SUBMITTED"
    )
    template = "client_portal/_client_card.html" if portal else "approvals/partials/_approval_row.html"
    html = render_to_string(
        template, dict(post=post, workspace=bound.workspace, can_approve=True, display_timezone="UTC")
    )
    assert "NOT SUBMITTED" not in html and "data-review-caption" in html
    assert ("Shared draft" in html) == (own is None)
    assert ("No caption" in html) == (own == "")
    assert ("Private &amp; &lt;signed&gt;" in html) == bool(own)
    assert "<signed>" not in html


@pytest.mark.parametrize(
    "op,end_state",
    [
        ("approve", "approved"),
        ("request_changes", "changes_requested"),
        ("reject", "rejected"),
        ("request_hold", "on_hold"),
    ],
)
def test_portal_does_not_decide_unseen_rows_or_stale_channel(client, bound, op, end_state):
    import re

    post_state = "approved" if op == "request_hold" else "pending_client"
    row = fixtures.target(bound, post_state, "Hidden shared")
    row.platform_specific_caption = "Shown"
    row.save()
    other = SocialAccount.objects.create(workspace=bound.workspace, platform="facebook", account_platform_id="other")
    hidden = PlatformPost.objects.create(
        post=row.post, social_account=other, status="pending_review", platform_specific_caption="For internal only"
    )
    session = client.session
    session["is_portal_session"] = True
    session["portal_workspace_id"] = str(bound.workspace_id)
    session.save()
    url = reverse("client_portal:" + op, args=[row.post_id])
    page = reverse("client_portal:approval_queue")

    def proof():
        r = client.get(page)
        assert r.status_code == 200
        html = r.content.decode()
        assert "For internal only" not in html and "Hidden shared" not in html and row.effective_caption in html
        control = re.search('name="reviewed_bundle" value="([^"]+)"', html)
        assert control is not None
        return control.group(1)

    form = {"comment": "Review"}
    assert client.post(url, form).status_code in (400, 409)
    form["reviewed_bundle"] = proof()
    row.platform_specific_caption = "Changed"
    row.save()
    assert client.post(url, form).status_code in (400, 409)
    row.refresh_from_db()
    assert row.status == post_state
    form["reviewed_bundle"] = proof()
    with patch("apps.approvals.services.notify"):
        assert client.post(url, form).status_code == 302
    hidden.refresh_from_db()
    row.refresh_from_db()
    assert hidden.status == "pending_review" and row.status == end_state


@pytest.mark.parametrize("portal", [False, True])
def test_mixed_review_preserves_user_text_and_link(bound, portal):
    from django.template.loader import render_to_string

    from apps.ui_zh.middleware import translate_html

    state = "pending_client" if portal else "pending_review"
    row = fixtures.target(bound, state, "Facebook body")
    row.platform_specific_caption = "Settings"
    row.platform_extra = {"link_url": "https://example.com/path"}
    row.save()
    other = SocialAccount.objects.create(workspace=bound.workspace, platform="facebook", account_platform_id="other")
    PlatformPost.objects.create(social_account=other, post=row.post, status=state)
    template = "client_portal/_client_card.html" if portal else "approvals/partials/_approval_row.html"
    html = translate_html(
        render_to_string(template, dict(post=row.post, workspace=bound.workspace, display_timezone="UTC"))
    )
    assert (
        "Settings\nhttps://example.com/path" in html
        and "Facebook body" in html
        and html.count("data-review-caption") == 2
    )


@pytest.mark.parametrize("op", ["approve", "request_changes"])
def test_internal_unversioned_parent_action_cannot_sweep_in_channel_draft(client, bound, op):
    sibling = SocialAccount.objects.create(
        workspace=bound.workspace, platform="facebook", account_platform_id="sibling"
    )
    pending = fixtures.target(sibling, "pending_review", "Review")
    row = PlatformPost.objects.create(
        post=pending.post, social_account=bound, status="draft", platform_specific_caption="Not reviewed"
    )
    path = reverse("approvals:" + op, args=[bound.workspace_id, row.post_id])
    res = client.post(path, {"comment": "Feedback"})
    row.refresh_from_db()
    pending.refresh_from_db()
    assert res.status_code == 409 and row.status == "draft" and pending.status == "pending_review"


@pytest.mark.parametrize("explicit", [True, False])
@pytest.mark.parametrize("signed", [True, False])
def test_upload_never_drains_a_second_tabs_media(client, ws, explicit, signed):
    from django.core.files.uploadedfile import SimpleUploadedFile

    from apps.calendar.test_bulk_media_revision import png

    account = SocialAccount.objects.create(workspace=ws, platform="facebook", account_platform_id="upload")
    post = fixtures.target(account, "draft", "Media order").post
    first = photo(account, "first")
    other = photo(account, "other")
    session = client.session
    key = f"pending_media_{ws.pk}"
    before = [str(other.pk), str(first.pk)]
    session[key] = before
    session.save()
    data = {"file": SimpleUploadedFile("uploaded.png", png(), "image/png")}
    headers = {"HTTP_X_COMPOSER_SHEET": sheet(client, account, post)} if signed else {}
    if explicit:
        data["pending_media_ids"] = str(first.pk)
    with patch("apps.media_library.tasks.process_media_asset"):
        result = client.post(reverse("composer:upload_media_post", args=[ws.pk, post.pk]), data, **headers)
    assert result.status_code == 200
    stored = list(post.media_attachments.order_by("position").values_list("media_asset__filename", flat=True))
    assert stored == (["first.jpg", "uploaded.png"] if explicit else ["uploaded.png"])
    assert client.session[key] == (before if signed or not explicit else [str(other.pk)])
    post.refresh_from_db()
    assert len(post.editor_state["media"]) == len(stored)


def test_client_review_includes_translation_runtime_before_alpine(client, bound):
    fixtures.target(bound, "pending_client", "Body")
    session = client.session
    session["is_portal_session"] = True
    session["portal_workspace_id"] = str(bound.workspace_id)
    session.save()
    html = client.get(reverse("client_portal:approval_queue")).content.decode()
    catalog = reverse("ui_zh:javascript_catalog")
    assert catalog in html and html.index(catalog) < html.index("alpine.min.js")
