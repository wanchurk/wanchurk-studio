from unittest.mock import patch

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.composer.models import PlatformPost, Post
from apps.composer.services import create_post, require_publishable
from apps.members.models import WorkspaceMembership
from apps.social_accounts.models import SocialAccount
from apps.workspaces.models import Workspace


@pytest.fixture
def editor(client, organization, org_owner, user):
    user.tos_accepted_at = timezone.now()
    user.save(update_fields=["tos_accepted_at"])
    ws = Workspace.objects.create(organization=organization, name="Review room")
    WorkspaceMembership.objects.create(user=user, workspace=ws, workspace_role="owner")
    acct = SocialAccount.objects.create(
        workspace=ws,
        platform="youtube",
        account_platform_id="UCFiction",
        account_name="Review Channel",
        connection_status="connected",
    )
    client.force_login(user)
    return acct, reverse("composer:save_post", kwargs={"workspace_id": ws.pk})


def data(acct, action="save_draft"):
    payload = {
        "title": "Title",
        "caption": "Text",
        "action": action,
        "selected_accounts": str(acct.pk),
        f"yt_privacy_status_{acct.pk}": "unlisted",
        f"yt_made_for_kids_{acct.pk}": "false",
        f"yt_upload_notice_{acct.pk}": "yes",
    }
    pending_ids = getattr(acct, "_pending22_ids", None)
    if pending_ids:
        payload["pending_media_ids"] = list(pending_ids)
    return payload


def test_incomplete_draft_has_no_implied_choices(editor, client):
    acct, url = editor
    form = {k: v for k, v in data(acct).items() if not k.startswith("yt_")}
    assert client.post(url, form).status_code in {200, 204, 302}
    pp = PlatformPost.objects.get(social_account=acct)
    assert not pp.platform_extra.get("privacy_status")
    assert pp.platform_extra.get("self_declared_made_for_kids") is None
    assert not pp.platform_extra.get("youtube_notice_acknowledged")
    with pytest.raises(ValueError, match="YouTube"):
        require_publishable(pp, media_types={"video"})


@pytest.mark.parametrize(
    "action",
    [
        "schedule",
        "publish_now",
        "add_to_queue",
        "add_to_queue_priority",
        "submit_for_approval",
        "resubmit_for_approval",
    ],
)
def test_cannot_commit_bad_choices(editor, client, action):
    acct, url = editor
    payload = data(acct, action)
    payload[f"yt_privacy_status_{acct.pk}"] = "friends"
    with patch("apps.composer.views._composer_media_types", return_value={"video"}):
        res = client.post(url, payload)
    assert res.status_code == 400 and "youtube" in res.json()["errors"]
    assert not Post.objects.filter(workspace=acct.workspace).exists()


@pytest.mark.parametrize(
    ("key", "val"),
    [
        ("yt_upload_notice_", "no"),
        ("yt_privacy_status_", ["public", "private"]),
        ("yt_made_for_kids_", "off"),
        ("override_title_", "z" * 101),
        ("override_caption_", "海" * 1667),
    ],
)
def test_rejects_ambiguous_or_invalid_metadata(editor, client, key, val):
    acct, url = editor
    payload = data(acct, "schedule")
    payload[key + str(acct.pk)] = val
    with patch("apps.composer.views._composer_media_types", return_value={"video"}):
        res = client.post(url, payload)
    assert res.status_code == 400 and "youtube" in res.json()["errors"]
    assert not Post.objects.filter(workspace=acct.workspace).exists()


def test_scheduling_reads_explicit_values(editor, client):
    acct, url = editor
    payload = data(acct, "schedule")
    payload.update(
        scheduled_date=(timezone.now().date() + timezone.timedelta(days=5)).isoformat(), scheduled_time="12:00"
    )
    with patch("apps.composer.views._composer_media_types", return_value={"video"}):
        res = client.post(url, payload)
    assert res.status_code in {200, 204, 302}
    pp = PlatformPost.objects.get(social_account=acct)
    assert pp.platform_extra["privacy_status"] == "unlisted"
    assert pp.platform_extra["self_declared_made_for_kids"] is False
    assert pp.platform_extra.get("youtube_notice_acknowledged") is True
    require_publishable(pp, media_types={"video"})
    pp.platform_specific_title = "x" * 101
    with pytest.raises(ValueError, match="YouTube"):
        require_publishable(pp, media_types={"video"})


def test_scheduler_without_editor_never_defaults_public(editor):
    acct, _ = editor
    from apps.media_library.models import MediaAsset

    video = MediaAsset.objects.create(
        organization=acct.workspace.organization,
        workspace=acct.workspace,
        file="qa/video.mp4",
        filename="video.mp4",
        media_type="video",
        mime_type="video/mp4",
    )
    with pytest.raises(ValueError, match="YouTube"):
        create_post(
            workspace=acct.workspace,
            social_account=acct,
            caption="Body",
            title="Title",
            status="scheduled",
            scheduled_at=timezone.now() + timezone.timedelta(days=1),
            media_asset_ids=[video.pk],
        )
    assert not Post.objects.filter(workspace=acct.workspace).exists()


def test_editor_displays_upload_notice_and_both_terms(editor, client):
    acct, _ = editor
    result = client.get(reverse("composer:compose", kwargs={"workspace_id": acct.workspace_id}))
    assert result.status_code == 200
    dom = result.content.decode()
    assert "yt_upload_notice_" in dom
    assert "https://www.youtube.com/t/terms" in dom and "m.youtube.com/terms" in dom
    assert "YouTube Community Guidelines" in dom
    assert "privacy_status || 'public'" not in dom


def test_duplicate_never_inherits_upload_permission(editor, client):
    from apps.composer.services import clone_post

    acct, url = editor
    res = client.post(url, data(acct))
    assert res.status_code in (302, 200, 204)
    pp = PlatformPost.objects.get(social_account=acct)
    duplicate = clone_post(pp.post, author=pp.post.author).platform_posts.get()
    assert not duplicate.platform_extra.get("youtube_notice_acknowledged")
    with pytest.raises(ValueError, match="YouTube"):
        require_publishable(duplicate, media_types={"video"})


def test_worker_does_not_touch_credentials_for_unconfirmed_old_post(editor):
    from apps.publisher.engine import PublishEngine
    from providers.exceptions import PublishError

    acct, _ = editor
    post = Post.objects.create(workspace=acct.workspace, title="Title", caption="Before")
    child = PlatformPost.objects.create(
        post=post,
        social_account=acct,
        platform_extra={"privacy_status": "public", "self_declared_made_for_kids": False},
    )
    with (
        patch("apps.publisher.engine.usable_media_types", return_value={"video"}),
        patch(
            "apps.publisher.engine._provider_and_access_token", side_effect=AssertionError("credentials touched")
        ) as resolver,
        pytest.raises(PublishError, match="YouTube"),
    ):
        PublishEngine()._dispatch_to_provider(child)
    resolver.assert_not_called()


def test_preserve_author_spacing_and_reject_oversized_tags(editor, client):
    acct, url = editor
    form = data(acct, "schedule")
    form.update(
        scheduled_date=(timezone.now().date() + timezone.timedelta(days=5)).isoformat(),
        scheduled_time="12:00",
        title="  Title  ",
        caption="  First line  \n  Next  ",
    )
    with patch("apps.composer.views._composer_media_types", return_value={"video"}):
        res = client.post(url, {**form, f"yt_tags_{acct.pk}": "long" * 150})
        assert res.status_code == 400 and "youtube" in res.json()["errors"]
        assert client.post(url, form).status_code in (302, 200, 204)
    pp = PlatformPost.objects.get(social_account=acct)
    assert pp.effective_title == form["title"] and pp.effective_caption == form["caption"]


def test_preserve_platform_overrides(editor, client):
    acct, url = editor
    form = data(acct, "schedule")
    form.update(scheduled_date=(timezone.now().date() + timezone.timedelta(days=5)).isoformat(), scheduled_time="12:00")
    form[f"override_title_{acct.pk}"] = "  Video  "
    form[f"override_caption_{acct.pk}"] = "  two  lines \n end "
    with patch("apps.composer.views._composer_media_types", return_value={"video"}):
        assert client.post(url, form).status_code in (302, 200, 204)
    pp = PlatformPost.objects.get(social_account=acct)
    assert pp.effective_title == "  Video  " and pp.effective_caption == "  two  lines \n end "


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_preview_has_exact_video_title_and_caption(editor, client, lang):
    acct, _ = editor
    client.cookies["ui_lang"] = lang
    test_body = "body " * 80 + " final"
    response = client.post(
        reverse("composer:preview", kwargs={"workspace_id": acct.workspace_id}),
        {"selected_accounts": str(acct.pk), "title": "Home", "caption": test_body},
    )
    assert response.status_code == 200
    text = response.content.decode()
    assert ">Home</span>" in text and test_body in text
    assert "data-yt-preview-title" in text


def test_confirmed_content_change_requires_review(editor, client):
    acct, url = editor
    payload = data(acct, "schedule")
    payload.update(
        scheduled_date=(timezone.now().date() + timezone.timedelta(days=5)).isoformat(), scheduled_time="12:00"
    )
    with patch("apps.composer.views._composer_media_types", return_value={"video"}):
        assert client.post(url, payload).status_code in {200, 204, 302}
    pp = PlatformPost.objects.get(social_account=acct)
    require_publishable(pp, media_types={"video"})
    pp.post.caption = "Changed by another client"
    pp.post.save(update_fields=["caption"])
    with pytest.raises(ValueError, match="YouTube"):
        require_publishable(pp, media_types={"video"})


def test_shared_first_comment_requires_a_separate_decision(editor, client):
    acct, url = editor
    params = data(acct, "schedule")
    params.update(
        first_comment="Only post if approved",
        scheduled_date=(timezone.now().date() + timezone.timedelta(days=5)).isoformat(),
        scheduled_time="12:00",
    )
    with patch("apps.composer.views._composer_media_types", return_value={"video"}):
        res = client.post(url, params)
        assert res.status_code == 400 and "youtube" in res.json()["errors"]
        assert not Post.objects.filter(workspace=acct.workspace).exists()
        res = client.post(url, {**params, f"yt_first_comment_{acct.pk}": "no"})
        assert res.status_code in (302, 200, 204)
        pp = PlatformPost.objects.get(social_account=acct)
        assert not pp.effective_first_comment and pp.post.first_comment == "Only post if approved"
        assert client.post(url, {**params, f"yt_first_comment_{acct.pk}": "yes"}).status_code in (302, 200, 204)
        approved = PlatformPost.objects.filter(social_account=acct).exclude(pk=pp.pk).get()
        assert approved.effective_first_comment == "Only post if approved"
        assert approved.platform_extra.get("youtube_first_comment_approved") is True


def test_first_comment_worker_requires_acknowledged_unchanged_content(editor):
    from apps.publisher.engine import _post_first_comment_task

    acct, _ = editor
    post = Post.objects.create(workspace=acct.workspace, title="Title", caption="Body", first_comment="Not approved")
    child = PlatformPost.objects.create(
        post=post,
        social_account=acct,
        platform_post_id="local-only",
        status="published",
        first_comment_status="pending",
    )
    with patch("apps.publisher.engine._provider_and_access_token") as resolver:
        _post_first_comment_task.now(str(child.pk))
        resolver.assert_not_called()
    child.refresh_from_db()
    assert child.first_comment_status != "posted"


def test_foreign_or_non_image_thumbnail_is_not_scheduled(editor, client):
    from apps.media_library.models import MediaAsset

    account, url = editor
    foreign = Workspace.objects.create(organization=account.workspace.organization, name="Unrelated")
    for ws, kind in ((foreign, "image"), (account.workspace, "video")):
        media = MediaAsset.objects.create(
            workspace=ws, organization=ws.organization, file="qa/cover", filename="cover", media_type=kind
        )
        payload = data(account, "schedule")
        payload.update(
            scheduled_date=(timezone.now().date() + timezone.timedelta(days=5)).isoformat(), scheduled_time="12:00"
        )
        payload[f"yt_thumbnail_asset_id_{account.pk}"] = str(media.pk)
        with patch("apps.composer.views._composer_media_types", return_value={"video"}):
            result = client.post(url, payload)
            assert result.status_code == 400 and "youtube" in result.json()["errors"]
        assert not Post.objects.filter(workspace=account.workspace).exists()


def test_draft_reopen_includes_youtube_specific_copy(editor, client):
    account, url = editor
    payload = data(account)
    payload[f"override_title_{account.pk}"] = "Custom title"
    payload[f"override_caption_{account.pk}"] = "Only for this channel"
    assert client.post(url, payload).status_code in (302, 200, 204)
    post = Post.objects.get(workspace=account.workspace)
    body = client.get(
        reverse("composer:compose_edit", kwargs={"workspace_id": post.workspace_id, "post_id": post.pk})
    ).content.decode()
    assert "Custom title" in body and "Only for this channel" in body
    assert "composer-youtube-overrides" in body


def test_recurrence_needs_fresh_review_and_cannot_copy_api_fields(editor):
    from apps.calendar.models import RecurrenceRule
    from apps.calendar.tasks import generate_recurring_posts
    from apps.composer.models import PostMedia
    from apps.media_library.models import MediaAsset

    acct, _ = editor
    when = timezone.now() + timezone.timedelta(days=1)
    post = Post.objects.create(workspace=acct.workspace, title="Title", caption="Body", scheduled_at=when)
    clip = MediaAsset.objects.create(
        workspace=acct.workspace,
        organization=acct.workspace.organization,
        file="qa/clip.mp4",
        filename="clip.mp4",
        media_type="video",
    )
    PostMedia.objects.create(post=post, media_asset=clip, position=0)
    PlatformPost.objects.create(
        post=post,
        social_account=acct,
        platform_specific_title="Different title",
        status="scheduled",
        scheduled_at=when,
        platform_extra={
            "privacy_status": "private",
            "youtube_notice_acknowledged": True,
            "snippet": {"title": "api copy"},
        },
    )
    RecurrenceRule.objects.create(
        post=post, frequency="daily", interval=1, end_date=when.date() + timezone.timedelta(days=5)
    )
    generate_recurring_posts()
    copies = PlatformPost.objects.filter(social_account=acct).exclude(post=post)
    assert copies.exists()
    for child in copies:
        assert child.status == "draft" and child.scheduled_at is not None
        assert child.effective_title == "Different title" and "snippet" not in child.platform_extra
        assert not child.platform_extra.get("youtube_notice_acknowledged")


def media22(account, kind="video"):
    from django.core.files.uploadedfile import SimpleUploadedFile

    from apps.media_library.models import MediaAsset

    ext = "mp4" if kind == "video" else "png"
    mime = "video/mp4" if kind == "video" else "image/png"
    return MediaAsset.objects.create(
        workspace=account.workspace,
        organization=account.workspace.organization,
        file=SimpleUploadedFile(f"source-{kind}.{ext}", b"synthetic local fixture", content_type=mime),
        filename=f"source-{kind}.{ext}",
        media_type=kind,
        mime_type=mime,
        processing_status=MediaAsset.ProcessingStatus.COMPLETED,
    )


def pending22(client, account, clip):
    session = client.session
    session[f"pending_media_{account.workspace_id}"] = [str(clip.pk)]
    session.save()
    account._pending22_ids = [str(clip.pk)]


def timing22():
    return dict(scheduled_date=(timezone.now().date() + timezone.timedelta(days=5)).isoformat(), scheduled_time="12:00")


@pytest.mark.parametrize("action", ["add_to_queue", "add_to_queue_priority", "submit_for_approval", "schedule"])
def test_first_submission_has_actual_pending_video_and_current_review(editor, client, action):
    from datetime import time

    from apps.calendar.models import PostingSlot, Queue, QueueEntry

    account, url = editor
    clip = media22(account)
    pending22(client, account, clip)
    payload = data(account, action) | timing22()
    if "queue" in action:
        for day in range(7):
            PostingSlot.objects.create(social_account=account, day_of_week=day, time=time(9, 0))
        queue = Queue.objects.create(workspace=account.workspace, name="Q", social_account=account)
        payload["queue_id"] = str(queue.id)
    result = client.post(url, payload)
    assert result.status_code in (302, 200, 204)
    child = PlatformPost.objects.get(social_account=account)
    assert list(child.post.media_attachments.values_list("media_asset_id", flat=True)) == [clip.pk]
    assert not client.session.get(f"pending_media_{account.workspace_id}")
    if "queue" in action:
        assert QueueEntry.objects.filter(post=child.post).exists()
    require_publishable(child)


@pytest.mark.parametrize("field", ["video", "image"])
@pytest.mark.parametrize("mutation", ["version", "file"])
def test_media_review_is_invalid_after_in_place_edit(editor, client, field, mutation):
    from apps.media_library.models import MediaAssetVersion
    from apps.publisher.engine import PublishEngine
    from providers.exceptions import PublishError

    account, url = editor
    clip = media22(account)
    cover = media22(account, "image")
    pending22(client, account, clip)
    payload = data(account, "schedule") | timing22()
    payload[f"yt_thumbnail_asset_id_{account.pk}"] = str(cover.pk)
    assert client.post(url, payload).status_code in (302, 200, 204)
    child = PlatformPost.objects.get(social_account=account)
    require_publishable(child)
    asset = clip if field == "video" else cover
    if mutation == "version":
        asset.current_version = MediaAssetVersion.objects.create(media_asset=asset, version_number=2, file="qa/changed")
        asset.save(update_fields=["current_version"])
    else:
        from django.core.files.uploadedfile import SimpleUploadedFile

        asset.file = SimpleUploadedFile("new-object.bin", b"replaced fixture bytes")
        asset.save(update_fields=["file"])
    with pytest.raises(ValueError, match="YouTube"):
        require_publishable(child)
    with patch("apps.publisher.engine._provider_and_access_token") as resolve, pytest.raises(PublishError):
        PublishEngine()._dispatch_to_provider(child)
    resolve.assert_not_called()


@pytest.mark.parametrize("reason", ["comment", "tags", "no-action"])
def test_saving_draft_is_not_upload_permission(editor, client, reason):
    account, url = editor
    pending22(client, account, media22(account))
    payload = data(account)
    if reason == "comment":
        payload["first_comment"] = "Choose me"
    if reason == "tags":
        payload[f"yt_tags_{account.pk}"] = "t" * 99
    if reason == "no-action":
        payload.pop("action")
    res = client.post(url, payload)
    assert res.status_code in {200, 204, 302}
    child = PlatformPost.objects.get(social_account=account)
    with pytest.raises(ValueError, match="YouTube"):
        require_publishable(child)
    assert not child.platform_extra.get("youtube_reviewed_material") and not child.platform_extra.get(
        "youtube_notice_acknowledged"
    )


def test_invalid_grant_does_not_fall_back_to_stale_access(editor):
    from unittest.mock import Mock

    from apps.publisher.engine import _provider_and_access_token
    from providers.exceptions import OAuthError

    acct, _ = editor
    acct.oauth_access_token = "offline"
    acct.oauth_refresh_token = "offline-refresh"
    acct.token_expires_at = timezone.now() - timezone.timedelta(hours=1)
    acct.save(update_fields=["oauth_access_token", "oauth_refresh_token", "token_expires_at"])
    provider = Mock()
    provider.refresh_token.side_effect = OAuthError("revoked", raw_response={"error": "invalid_grant"}, retryable=False)
    with (
        patch("apps.publisher.engine.get_provider", return_value=provider),
        patch("apps.publisher.engine._resolve_publish_credentials", return_value={}),
        pytest.raises(OAuthError),
    ):
        _provider_and_access_token(acct)
    provider.refresh_token.assert_called_once()
    provider.publish_post.assert_not_called()
    provider.publish_comment.assert_not_called()
    assert not SocialAccount.objects.filter(pk=acct.pk).exists()


def test_empty_api_caption_and_own_first_comment_survive_edit(editor, client, user):
    acct, _ = editor
    post = create_post(
        workspace=acct.workspace,
        social_account=acct,
        author=user,
        caption="Shared",
        title="Shared title",
        first_comment="Shared first",
        status="draft",
        platform_overrides={acct.pk: {"caption": "", "first_comment": "Channel first"}},
    )
    body = client.get(
        reverse("composer:compose_edit", kwargs={"workspace_id": acct.workspace_id, "post_id": post.pk})
    ).content.decode()
    assert "Channel first" in body and "composer-youtube-overrides" in body
    payload = data(acct)
    payload.update(caption="Shared", first_comment="Shared first")
    payload[f"override_caption_{acct.pk}"] = ""
    payload[f"override_comment_{acct.pk}"] = "Channel first"
    assert client.post(
        reverse("composer:save_post_edit", kwargs={"workspace_id": acct.workspace_id, "post_id": post.pk}), payload
    ).status_code in {200, 204, 302}
    child = PlatformPost.objects.get(post=post)
    assert (
        child.effective_caption == ""
        and child.effective_first_comment == "Channel first"
        and child.effective_title == "Title"
    )
    assert not child.platform_extra.get("youtube_first_comment_approved")


@pytest.mark.parametrize("operation", ["upload", "first"])
def test_worker_revocation_during_dispatch_stops_without_requeue_or_orphan_log(editor, client, operation):
    from unittest.mock import Mock

    from apps.publisher.engine import PublishEngine, _post_first_comment_task
    from apps.publisher.models import PublishLog
    from providers.exceptions import OAuthError

    acct, url = editor
    acct.oauth_access_token = "offline"
    acct.oauth_refresh_token = "offline-refresh"
    acct.token_expires_at = timezone.now() - timezone.timedelta(hours=1)
    acct.save(update_fields=["oauth_access_token", "oauth_refresh_token", "token_expires_at"])
    pending22(client, acct, media22(acct))
    form = data(acct, "schedule") | timing22()
    form["first_comment"] = "First"
    form[f"yt_first_comment_{acct.pk}"] = "yes"
    assert client.post(url, form).status_code in (302, 200, 204)
    pp = PlatformPost.objects.get(social_account=acct)
    pp.status = "publishing" if operation == "upload" else "published"
    pp.first_comment_status = "pending"
    pp.platform_post_id = "video" if operation == "first" else ""
    pp.save(update_fields=["status", "first_comment_status", "platform_post_id"])
    provider = Mock()
    provider.refresh_token.side_effect = OAuthError("revoked", raw_response={"error": "invalid_grant"}, retryable=False)
    with (
        patch("apps.publisher.engine.get_provider", return_value=provider),
        patch("apps.publisher.engine._resolve_publish_credentials", return_value={}),
        patch.object(PublishEngine, "_schedule_retry") as retry,
    ):
        if operation == "upload":
            assert not PublishEngine()._publish_platform_post(pp)["success"]
        else:
            _post_first_comment_task.now(str(pp.pk))
    retry.assert_not_called()
    provider.refresh_token.assert_called_once()
    provider.publish_post.assert_not_called()
    provider.publish_comment.assert_not_called()
    assert not SocialAccount.objects.filter(pk=acct.pk).exists() and not PlatformPost.objects.filter(pk=pp.pk).exists()
    assert not PublishLog.objects.filter(platform_post_id=pp.pk).exists()


def test_actual_upload_worker_unknown_receipt_protects_retry_and_calendar(editor, client, tmp_path):
    from unittest.mock import Mock

    import httpx

    from apps.calendar.delivery_history import requires_platform_check
    from apps.publisher.engine import PublishEngine
    from providers.youtube import YouTubeProvider

    acct, url = editor
    pending22(client, acct, media22(acct))
    payload = data(acct, "schedule") | timing22()
    assert client.post(url, payload).status_code in {200, 302, 204}
    child = PlatformPost.objects.get(social_account=acct)
    child.status = "publishing"
    child.save(update_fields=["status"])
    video = tmp_path / "fixture.mp4"
    video.write_bytes(b"test-only")
    cache = Mock()
    cache.path_for.return_value = str(video)
    provider = YouTubeProvider({})
    init = httpx.Response(200, headers={"Location": "https://example.invalid/resume"})
    with (
        patch("apps.publisher.engine._provider_and_access_token", return_value=(provider, "local")),
        patch.object(provider, "_request", side_effect=[init, httpx.Response(200, content=b"")]) as send,
        patch.object(PublishEngine, "_schedule_retry") as retry,
    ):
        assert not PublishEngine()._publish_platform_post(child, media_cache=cache)["success"]
    retry.assert_not_called()
    assert send.call_count == 2
    child.refresh_from_db()
    assert child.status == "failed" and not child.next_retry_at and requires_platform_check([child])


def test_unknown_upload_legacy_log_and_primary_error_stop_calendar_retry():
    from types import SimpleNamespace

    from apps.calendar.delivery_history import failure_reason
    from apps.social_accounts.error_messages import PUBLISH_GENERIC_MESSAGE

    message = "Upload unconfirmed. Check YouTube Studio before retrying."
    old = SimpleNamespace(error_message=message, status_code=None, response_body="")
    assert failure_reason(old, PUBLISH_GENERIC_MESSAGE) == "uncertain"
    assert failure_reason(None, message) == "uncertain"


@pytest.mark.parametrize("mode", ["unchanged", "replaced_in_storage_step", "revoked_during_download"])
def test_live_guard_before_final_provider_call(editor, client, tmp_path, mode):
    from unittest.mock import Mock

    from apps.publisher.engine import PublishEngine
    from providers.exceptions import PublishError
    from providers.types import PublishResult
    from providers.youtube import YouTubeProvider

    acct, url = editor
    clip = media22(acct)
    pending22(client, acct, clip)
    payload = data(acct, "schedule") | timing22()
    payload["caption"] = "Shared"
    payload[f"override_caption_{acct.pk}"] = ""
    assert client.post(url, payload).status_code in {200, 302, 204}
    pp = PlatformPost.objects.get(social_account=acct)
    pp.status = "publishing"
    pp.save(update_fields=["status"])
    cache = Mock()
    video = tmp_path / "fixture.mp4"
    video.write_bytes(b"test-only")

    def download(_asset):
        if mode == "replaced_in_storage_step":
            clip.file = "qa/replaced"
            clip.save(update_fields=["file"])
        elif mode == "revoked_during_download":
            SocialAccount.objects.filter(pk=acct.pk).update(connection_status="disconnected")
        return str(video)

    cache.path_for.side_effect = download
    provider = YouTubeProvider({})
    with (
        patch("apps.publisher.engine._provider_and_access_token", return_value=(provider, "local")),
        patch.object(provider, "publish_post", return_value=PublishResult(platform_post_id="fixture")) as send,
    ):
        if mode == "unchanged":
            result = PublishEngine()._dispatch_to_provider(pp, media_cache=cache)
            assert result["success"] and result["platform_post_id"] == "fixture"
            send.assert_called_once()
            assert send.call_args.args[1].description == ""
        else:
            with pytest.raises(PublishError):
                PublishEngine()._dispatch_to_provider(pp, media_cache=cache)
            send.assert_not_called()


@pytest.mark.parametrize("choice", [None, "yes", "no"])
def test_channel_specific_first_comment_decision(editor, client, choice):
    acct, url = editor
    clip = media22(acct)
    pending22(client, acct, clip)
    form = data(acct, "schedule") | timing22()
    form[f"override_comment_{acct.pk}"] = "Channel only"
    if choice:
        form[f"yt_first_comment_{acct.pk}"] = choice
    response = client.post(url, form)
    if not choice:
        assert response.status_code == 400 and not PlatformPost.objects.filter(social_account=acct).exists()
        return
    assert response.status_code in {200, 204, 302}
    child = PlatformPost.objects.get(social_account=acct)
    assert child.effective_first_comment == ("Channel only" if choice == "yes" else "")
    require_publishable(child)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("mode", ["due", "retry", "held", "rescheduled", "renewed", "unknown"])
def test_youtube_poll_claim_and_final_dispatch(editor, client, tmp_path, mode):
    """Use the actual scheduler, worker threads and adapter; never contact YouTube."""
    import httpx

    from apps.calendar.delivery_history import requires_platform_check
    from apps.publisher.engine import PublishEngine
    from apps.publisher.models import PublishLog
    from providers.youtube import YouTubeProvider

    account, url = editor
    pending22(client, account, media22(account))
    form = data(account, "schedule") | timing22()
    form[f"yt_privacy_status_{account.pk}"] = "private"
    assert client.post(url, form).status_code in {200, 204, 302}
    item = PlatformPost.objects.get(social_account=account)
    assert item.status == PlatformPost.Status.SCHEDULED
    require_publishable(item)
    past = timezone.now() - timezone.timedelta(minutes=1)
    row = PlatformPost.objects.filter(pk=item.pk)
    if mode == "retry":
        # The scheduled time is still in the future; only the retry loop can claim it.
        row.update(retry_count=1, next_retry_at=past)
    else:
        row.update(scheduled_at=past)
    engine = PublishEngine()
    provider = YouTubeProvider({})
    video = tmp_path / "offline.mp4"
    video.write_bytes(b"local video fixture")
    observed = []

    def download(asset):
        observed.append(row.get().status)
        if mode == "held":
            row.update(status=PlatformPost.Status.ON_HOLD)
        elif mode == "rescheduled":
            row.update(status=PlatformPost.Status.SCHEDULED, scheduled_at=timezone.now() + timezone.timedelta(days=1))
        elif mode == "renewed":
            SocialAccount.objects.filter(pk=account.pk).update(
                youtube_data_generation=account.youtube_data_generation + 1
            )
        return str(video)

    init = httpx.Response(200, headers={"Location": "https://example.invalid/upload"})
    final = (
        httpx.Response(200, content=b"") if mode == "unknown" else httpx.Response(200, json={"id": "fixture-result"})
    )
    with (
        patch("apps.publisher.engine._provider_and_access_token", return_value=(provider, "offline")),
        patch("apps.publisher.engine._SharedMediaCache.path_for", side_effect=download),
        patch.object(provider, "_request", side_effect=[init, final]) as outbound,
    ):
        engine.poll_and_publish()
        item.refresh_from_db()
        assert observed == [PlatformPost.Status.PUBLISHING]
        if mode in {"held", "rescheduled", "renewed"}:
            outbound.assert_not_called()
            expected = {"held": "on_hold", "rescheduled": "scheduled", "renewed": "failed"}
            assert item.status == expected[mode]
            assert not item.platform_post_id and item.published_at is None
        else:
            assert [call.args[0] for call in outbound.call_args_list] == ["POST", "PUT"], (
                item.status,
                item.publish_error,
            )
            metadata = outbound.call_args_list[0].kwargs["json"]
            assert metadata["status"] == {"privacyStatus": "private", "selfDeclaredMadeForKids": False}
            assert (
                metadata["snippet"]["title"] == form["title"] and metadata["snippet"]["description"] == form["caption"]
            )
            if mode == "unknown":
                assert item.status == "failed" and requires_platform_check([item]) and not item.next_retry_at
            else:
                assert item.status == "published" and item.platform_post_id == "fixture-result" and item.published_at
                assert item.post.published_at and item.retry_count == 0 and not item.next_retry_at
                assert PublishLog.objects.filter(platform_post=item, status_code=200).count() == 1
        sent = outbound.call_count
        assert engine.poll_and_publish() == 0
        assert outbound.call_count == sent and len(observed) == 1


def test_unclaimed_youtube_row_never_dispatches(editor, client, tmp_path):
    from unittest.mock import Mock

    from apps.publisher.engine import PublishEngine
    from providers.exceptions import PublishError
    from providers.youtube import YouTubeProvider

    account, url = editor
    pending22(client, account, media22(account))
    assert client.post(url, data(account, "schedule") | timing22()).status_code in {200, 204, 302}
    item = PlatformPost.objects.get(social_account=account)
    assert item.status == PlatformPost.Status.SCHEDULED
    provider = YouTubeProvider({})
    cache = Mock()
    cache.path_for.return_value = str(tmp_path / "unused.mp4")
    with (
        patch("apps.publisher.engine._provider_and_access_token", return_value=(provider, "offline")),
        patch.object(provider, "publish_post") as send,
        pytest.raises(PublishError),
    ):
        PublishEngine()._dispatch_to_provider(item, media_cache=cache)
    send.assert_not_called()
