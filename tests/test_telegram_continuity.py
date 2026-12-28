"""Cross-tab continuity and shared publication gates, without any provider calls."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.calendar.models import Queue, QueueEntry
from apps.calendar.services import create_default_queue_and_slots
from apps.composer.models import PlatformPost, PostMedia
from apps.composer.services import clone_post, transition_platform_post
from apps.members.models import WorkspaceMembership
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
    with patch("apps.approvals.services._notify_reviewers"), patch("apps.approvals.services.notify"):
        yield


@pytest.fixture
def page(ws):
    a = SocialAccount.objects.create(
        workspace=ws, platform="facebook", account_name="Page", account_platform_id="fb-page"
    )
    create_default_queue_and_slots(a)
    return a


@pytest.mark.parametrize("change", ["plain", "attachment", "lost", "delivery", "signed"])
def test_legacy_text_continuation_requires_an_untouched_text_draft(client, page, user, change):
    from apps.composer.models import Post

    path = reverse("composer:autosave", args=[page.workspace_id])
    start = {"caption": "Text one"}
    if change == "signed":
        start["composer_sheet"] = sheet(client, page)
    assert client.post(path, start).status_code == 200
    draft = Post.objects.get(author=user, workspace=page.workspace, caption="Text one")
    if change in {"attachment", "lost"}:
        asset = photo(page)
        PostMedia.objects.create(post=draft, media_asset=asset)
        if change == "lost":
            asset.delete()
    if change == "delivery":
        PlatformPost.objects.create(post=draft, social_account=page, status="draft")
    reply = client.post(path, {"_autosave_post_id": str(draft.pk), "caption": "Text two"})
    draft.refresh_from_db()
    if change == "plain":
        assert reply.status_code == 200 and draft.caption == "Text two"
    else:
        assert reply.status_code in (400, 409) and draft.caption == "Text one"
    assert not draft.queue_entries.exists()


def test_autosave_errors_only_use_the_localized_inline_alert(client, page):
    from html.parser import HTMLParser

    class Trigger(HTMLParser):
        handled = []

        def handle_starttag(self, tag, attrs):
            props = dict(attrs)
            if props.get("id") == "autosave-trigger":
                self.handled.append(
                    "data-no-error-toast" in props and "formError" in props.get("@htmx:response-error", "")
                )

    parser = Trigger()
    parser.feed(client.get(reverse("composer:compose", args=[page.workspace_id])).content.decode())
    assert parser.handled == [True]


@pytest.mark.parametrize("change", ["replace", "remove", "cascade"])
def test_unsigned_pre_upgrade_saved_post_cannot_guess_current_attachments(client, page, user, change):
    pp = fixtures.target(page, "draft", "Existing")
    p = pp.post
    p.author = user
    p.scheduled_at = None
    p.save()
    a = photo(page)
    attachment = PostMedia.objects.create(post=p, media_asset=a)
    if change == "replace":
        other = photo(page, "replacement")
        attachment.media_asset = other
        attachment.save()
    elif change == "remove":
        attachment.delete()
    else:
        a.delete()
    path = reverse("composer:save_post_edit", args=[page.workspace_id, p.pk])
    origin = reverse("composer:compose_edit", args=[page.workspace_id, p.pk])
    response = client.post(
        path,
        {
            "caption": "Old form",
            "action": "add_to_queue",
            "selected_accounts": str(page.pk),
            "_autosave_post_id": str(p.pk),
        },
        HTTP_HX_REQUEST="true",
        HTTP_HX_CURRENT_URL=origin,
    )
    p.refresh_from_db()
    pp.refresh_from_db()
    assert (
        response.status_code in (400, 409)
        and p.caption == "Existing"
        and pp.status == "draft"
        and not p.queue_entries.exists()
    )


@pytest.mark.parametrize("route", ["drag", "bulk", "dispatch", "service"])
@pytest.mark.parametrize("shape", ["preexisting", "autosaved", "clone", "clone_after_loss"])
def test_ordinary_saved_media_loss_never_reaches_publisher(client, user, page, route, shape):
    pp = fixtures.target(page, "draft", "Existing")
    post = pp.post
    post.author = user
    post.scheduled_at = None
    post.save()
    a = photo(page)
    PostMedia.objects.create(post=post, media_asset=a)
    if shape != "preexisting":
        response = client.post(
            reverse("composer:autosave_edit", args=[page.workspace_id, post.pk]),
            {
                "caption": "Saved",
                "composer_sheet": sheet(client, page, post),
                "selected_accounts": str(page.pk),
                "attached_media_ids": str(a.pk),
            },
        )
        assert response.status_code == 200
    if shape == "clone_after_loss":
        a.delete()
    if shape.startswith("clone"):
        post = clone_post(post, author=user)
        pp = post.platform_posts.get()
    if shape != "clone_after_loss":
        a.delete()
    pp.refresh_from_db()
    when = timezone.now() + timedelta(days=1)
    if route == "drag":
        res = client.post(
            reverse("calendar:reschedule", args=[page.workspace_id]),
            {"platform_post_id": str(pp.pk), "new_datetime": when.isoformat()},
        )
        assert res.status_code == 400
    elif route == "bulk":
        res = client.post(
            reverse("calendar:bulk_platform_action", args=[page.workspace_id]),
            {"action": "publish", "platform_post_ids": [str(pp.pk)]},
        )
        assert res.status_code == 400
    elif route == "dispatch":
        from apps.publisher.engine import PublishEngine, PublishError

        with patch(
            "apps.publisher.engine._provider_and_access_token", side_effect=AssertionError("provider reached")
        ) as obtain:
            with pytest.raises(PublishError):
                PublishEngine()._dispatch_to_provider(pp)
            obtain.assert_not_called()
    else:
        with pytest.raises(ValueError):
            transition_platform_post(pp, "scheduled", scheduled_at=when)
    pp.refresh_from_db()
    post.refresh_from_db()
    assert pp.status == "draft" and not pp.scheduled_at and not post.queue_entries.exists()


@pytest.mark.parametrize("operation", ["add", "remove", "upload"])
def test_shared_attachment_mutation_cannot_undo_sibling_approval(client, bound, page, operation):
    pp = fixtures.target(bound, "approved", "Keep")
    when = timezone.now() + timedelta(days=4)
    pp.scheduled_at = when
    pp.save()
    post = pp.post
    PlatformPost.objects.create(post=post, social_account=page, status="draft")
    a = photo(bound)
    m = PostMedia.objects.create(post=post, media_asset=a)
    QueueEntry.objects.create(
        post=post, queue=Queue.objects.get(social_account=bound), assigned_slot_datetime=when, position=1
    )

    def snapshot():
        return (
            PlatformPost.objects.filter(pk=pp.pk).values().get(),
            list(post.media_attachments.values()),
            list(post.queue_entries.values()),
        )

    prev = snapshot()
    ids = [bound.workspace_id, post.pk]
    token = client.get(reverse("composer:compose_edit", args=ids), {"account": str(page.pk)}).context["composer_sheet"]
    if operation == "add":
        url = reverse("composer:attach_media", args=ids)
        data = {"media_asset_id": str(photo(page, "other").pk)}
    elif operation == "upload":
        from django.core.files.uploadedfile import SimpleUploadedFile

        from apps.calendar.test_bulk_media_revision import png

        url = reverse("composer:upload_media_post", args=ids)
        data = {"file": SimpleUploadedFile("extra.png", png(), "image/png")}
    else:
        url = reverse("composer:remove_media", args=[*ids, m.pk])
        data = {}
    from apps.media_library.models import MediaAsset

    before = MediaAsset.objects.count()
    with patch("apps.media_library.tasks.process_media_asset"):
        res = client.post(url, data, HTTP_X_COMPOSER_SHEET=token)
    assert res.status_code in (400, 403, 409) and snapshot() == prev and before == MediaAsset.objects.count()


@pytest.mark.parametrize("kind", ["auto", "save", "queue"])
def test_unchanged_second_tab_cannot_restore_old_caption(client, bound, kind):
    pp = fixtures.target(bound, "draft", "Shared")
    post = pp.post
    a = photo(bound)
    PostMedia.objects.create(post=post, media_asset=a)
    first = sheet(client, bound, post)
    other = sheet(client, bound, post)

    def data(key, mode):
        return {
            "composer_sheet": key,
            "attached_media_ids": str(a.pk),
            "caption": "Shared",
            "selected_accounts": str(bound.pk),
            f"caption_mode_{bound.pk}": mode,
            f"override_caption_{bound.pk}": "",
        }

    url = reverse("composer:autosave_edit", args=[bound.workspace_id, post.pk])
    assert client.post(url, data(first, "custom")).status_code == 200
    pp.refresh_from_db()
    assert pp.platform_specific_caption == ""
    if kind == "auto":
        res = client.post(url, data(other, "inherit"))
    else:
        res = client.post(
            reverse("composer:save_post_edit", args=[bound.workspace_id, post.pk]),
            dict(data(other, "inherit"), action="save_draft" if kind == "save" else "add_to_queue"),
        )
    pp.refresh_from_db()
    assert (
        res.status_code == 409
        and pp.platform_specific_caption == ""
        and pp.status == "draft"
        and not post.queue_entries.exists()
    )
    assert client.post(url, data(first, "inherit")).status_code == 200
    pp.refresh_from_db()
    assert pp.platform_specific_caption is None


@pytest.mark.parametrize("target", ["approved", "pending_client"])
def test_status_chip_cannot_substitute_a_signed_decision(client, bound, target):
    bound.workspace.approval_workflow_mode = "required_internal_and_client"
    bound.workspace.save()
    pp = fixtures.target(bound, "pending_review", "Keep")
    res = client.post(
        reverse("composer:transition_platform_post", args=[bound.workspace_id, pp.post_id, pp.pk]),
        {"target_status": target},
    )
    pp.refresh_from_db()
    assert (
        res.status_code in (400, 403, 409) and pp.status == "pending_review" and not pp.post.approval_actions.exists()
    )


def test_viewer_loses_portal_access_and_prior_control(client, user, bound):
    import re

    pp = fixtures.target(bound, "pending_client", "Review")
    ws = bound.workspace
    member = WorkspaceMembership.objects.get(workspace=ws, user=user)
    member.workspace_role = "client"
    member.save()
    session = client.session
    session["is_portal_session"] = True
    session["portal_workspace_id"] = str(ws.pk)
    session.save()
    page = reverse("client_portal:approval_queue")
    resp = client.get(page)
    assert resp.status_code == 200
    control = re.search('name="reviewed_bundle" value="([^"]+)"', resp.content.decode())
    assert control
    member.workspace_role = "viewer"
    member.save()
    denied = client.get(page)
    result = client.post(reverse("client_portal:approve", args=[pp.post_id]), {"reviewed_bundle": control.group(1)})
    pp.refresh_from_db()
    assert (
        denied.status_code in (302, 403, 404)
        and result.status_code in (302, 403, 404)
        and pp.status == "pending_client"
        and not pp.post.approval_actions.exists()
    )


def test_schedule_service_reloads_saved_state_and_locks_in_order(page):
    pp = fixtures.target(page, "draft", "Keep")
    when = timezone.now() + timedelta(days=2)
    with CaptureQueriesContext(connection) as queries:
        transition_platform_post(pp, "scheduled", scheduled_at=when)
    locks = [q["sql"] for q in queries.captured_queries if "FOR UPDATE" in q["sql"]]
    assert len(locks) >= 2 and '"composer_post"' in locks[0] and '"composer_platform_post"' in locks[1]
    pp.refresh_from_db()
    assert pp.scheduled_at == when and pp.status == "scheduled"
